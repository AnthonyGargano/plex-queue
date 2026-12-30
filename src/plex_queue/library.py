from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from plex_queue.models import Copy
from plex_queue.place import cleaned_title, is_sample_or_trailer
from plex_queue.plexdb import read_plex
from plex_queue.titles import (
    Request,
    franchise_match,
    is_release_only_label,
    parse_request,
    phrase_match,
    screen_height,
    title_after_season,
    title_before_season,
    series_year,
    tokenize,
    video_height,
)

log = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".m2ts"}
SKIP_DIRS = {"$recycle.bin", "system volume information", ".trash"}


class Library:
    def __init__(self, plex_db: Path | None, roots: list[Path]):
        self.plex_db = plex_db
        self.roots = roots
        self.copies: list[Copy] = []
        self.notes: list[str] = []
        self.loaded = False
        self._lock = threading.RLock()

    def invalidate(self) -> None:
        """Mark the index stale without forcing an immediate full drive walk."""
        with self._lock:
            self.loaded = False
            self.copies = []

    def ensure_fresh(self, include_disk: bool = True) -> None:
        """Refresh under the library lock if the index was invalidated."""
        with self._lock:
            if not self.loaded:
                self._refresh_unlocked(include_disk)

    def refresh(self, include_disk: bool = True) -> None:
        with self._lock:
            self._refresh_unlocked(include_disk)

    def note_files(self, paths: list[Path] | tuple[Path, ...]) -> int:
        """Fold newly imported videos into the index without a full drive walk."""
        with self._lock:
            if not self.loaded:
                # Warm from Plex only; then append the new paths (no multi-drive walk).
                self._refresh_unlocked(include_disk=False)
            known = {_key(copy.path) for copy in self.copies}
            added = 0
            for path in paths:
                for video in _videos_from(path):
                    key = _key(str(video))
                    if key in known:
                        continue
                    if is_sample_or_trailer(video.stem):
                        continue
                    self.copies.append(copy_from_file(video))
                    known.add(key)
                    added += 1
            if added:
                log.info("library noted %s new file(s) without a full walk", added)
            return added

    def remember_move(self, source: Path, dest: Path) -> None:
        """Update the in-memory index after a tidy move without re-reading Plex.

        Batch ``tidy apply moves`` used to call note_files()+invalidate() per
        file, which reopened the Plex DB thousands of times and eventually
        crashed with ``database disk image is malformed``.
        """
        with self._lock:
            if not self.loaded:
                return
            src_key = _key(str(source))
            self.copies = [
                copy for copy in self.copies if _key(copy.path) != src_key
            ]
            known = {_key(copy.path) for copy in self.copies}
            for video in _videos_from(dest):
                key = _key(str(video))
                if key in known:
                    continue
                if is_sample_or_trailer(video.stem):
                    continue
                self.copies.append(copy_from_file(video))
                known.add(key)

    def forget_files(self, paths: list[Path] | tuple[Path, ...]) -> None:
        """Evict retired library files from the in-memory index without a walk."""
        if not paths:
            return
        retired = {_key(str(path)) for path in paths}
        with self._lock:
            if not self.loaded:
                return
            self.copies = [
                copy for copy in self.copies if _key(copy.path) not in retired
            ]

    def _refresh_unlocked(self, include_disk: bool = True) -> None:
        copies: list[Copy] = []
        notes: list[str] = []
        known_paths: set[str] = set()
        plex_skipped = False
        if self.plex_db and self.plex_db.exists():
            try:
                plex_copies = load_plex(self.plex_db)
            except (OSError, sqlite3.Error) as exc:
                # Live PMS writes often surface as "database disk image is malformed".
                # Keep the index usable from disk (or empty) and retry Plex next refresh.
                log.warning("Plex index skipped: %s", exc)
                notes.append(
                    "Plex index skipped (database busy or unreadable); "
                    "using disk files only this pass."
                )
                plex_copies = []
                plex_skipped = True
            copies.extend(plex_copies)
            known_paths.update(_key(copy.path) for copy in plex_copies)
            if plex_copies:
                notes.append(f"Plex index: {len(plex_copies)} files")
        elif self.plex_db:
            notes.append(f"Plex database not found at {self.plex_db}")
        else:
            notes.append("No Plex database configured")

        disk_count = 0
        if include_disk:
            for root in self.roots:
                if not root.is_dir():
                    notes.append(f"Drive not connected: {root}")
                    continue
                for path in _walk_videos(root):
                    if _key(str(path)) in known_paths:
                        continue
                    if is_sample_or_trailer(path.stem):
                        continue
                    copies.append(copy_from_file(path))
                    disk_count += 1
            if disk_count:
                notes.append(f"Extra files on disk, not yet in Plex: {disk_count}")
        else:
            notes.append("Disk walk skipped; using the Plex index only.")
        self.copies = copies
        self.notes = notes
        # A Plex-only warm that skipped the DB must not look loaded: find()
        # would trust a thin index and re-queue titles already on disk.
        self.loaded = not (plex_skipped and not include_disk)
        log.info("library ready: %s copies", len(copies))

    def find(self, request: Request) -> list[Copy]:
        with self._lock:
            if not self.loaded:
                self._refresh_unlocked(True)
            return self._find_unlocked(request)

    def find_if_loaded(self, request: Request) -> list[Copy]:
        """Match against the index already in memory.

        Unlike ``find``, this never starts a drive walk. Import uses it so a
        concurrent ``invalidate()`` cannot turn a shelf lookup into a full scan.
        """
        with self._lock:
            if not self.loaded:
                return []
            return self._find_unlocked(request)

    def _find_unlocked(self, request: Request) -> list[Copy]:
        if not request.tokens:
            return []
        found = []
        matcher = franchise_match if request.collection else phrase_match
        for copy in self.copies:
            if request.kind == "movie" and copy.kind == "episode":
                continue
            if request.kind == "show" and copy.kind == "movie":
                continue
            if request.kind == "show" and copy.kind == "file" and not copy.season:
                continue
            if copy.tokens:
                tokens = copy.tokens
            else:
                raw = copy.show if copy.kind == "episode" else copy.title
                tokens = tuple(tokenize(cleaned_title(raw or "") or (raw or "")))
            if not matcher(request.tokens, list(tokens)):
                continue
            # Movies and loose files still use the copy year. Episodes are
            # filtered below so a classic series year cannot hide behind Sxx.
            if (
                request.year
                and not request.collection
                and copy.kind != "episode"
                and copy.year
                and copy.year != request.year
            ):
                continue
            if request.season or request.episode:
                if copy.season != request.season:
                    continue
                if request.episode and copy.episode != request.episode:
                    continue
            found.append(copy)
        if request.year and not request.collection and request.kind != "movie":
            from plex_queue.identity import MATCH, copy_match

            found = [
                copy for copy in found
                if copy_match(request.year, copy) == MATCH
            ]
        return found


def make_copy(
    kind: str,
    title: str,
    year: int | None,
    show: str | None,
    season: int | None,
    episode: int | None,
    height: int | None,
    path: str,
) -> Copy:
    # Normalize release/folder names before tokenizing so "Movie.Name.2019.1080p"
    # matches queries like "Movie Name", not the raw filename.
    match_name = show if kind == "episode" and show else title
    normalized = cleaned_title(match_name or "") or (match_name or "")
    return Copy(
        kind, title, year, show, season, episode, height, path,
        tuple(tokenize(normalized)),
    )


def copy_from_file(path: Path) -> Copy:
    parsed = parse_request(path.stem)
    kind = "episode" if parsed.season else "file"
    # Prefer a cleaned title for matching; keep the stem only as a fallback label.
    nice = cleaned_title(path.stem) or path.stem
    if not parsed.season:
        return make_copy(
            kind, nice, parsed.year, None, None, None,
            video_height(path.stem), str(path),
        )
    # Show folder = text before SxxExx, not the episode title after it.
    # "I Spy - S03E05 - Philotimo" → show "I Spy", title "Philotimo".
    # Tag-only heads (1080p / REPACK / Complete) fall through to parent folders.
    stem_head = title_before_season(path.stem)
    show = _usable_show_head(stem_head) or ""
    if not show:
        show = _show_from_parent_folders(path) or ""
    if not show:
        # Never fall back to the full cleaned stem here — after a season marker
        # it still carries pack words and/or the episode title as a fake show.
        show = "Unknown Show"
    ep_tail = title_after_season(path.stem)
    title = (cleaned_title(ep_tail) or ep_tail) if ep_tail else show
    # Only a folder year or a year before Sxx is a classified premiere year.
    year = _year_from_show_folder(path) or series_year(path.stem)
    return make_copy(
        kind, title, year, show, parsed.season, parsed.episode,
        video_height(path.stem), str(path),
    )


def _usable_show_head(head: str | None) -> str | None:
    if not head:
        return None
    # Check the raw head first — cleaned_title can strip "Series" and leave
    # a lone keep-word like "Complete" that would look like a show name.
    if is_release_only_label(head):
        return None
    cleaned = cleaned_title(head) or ""
    if not cleaned or is_release_only_label(cleaned):
        return None
    return cleaned


def _is_season_folder(name: str) -> bool:
    """True for Season 5, S05, and Show - Season 5 folder names."""
    if not name:
        return False
    if re.match(r"(?i)^(?:season\s*\d+|s\d{1,2})\b", name):
        return True
    return parse_request(name).season is not None


def _show_folder_name(path: Path) -> str:
    """Show folder for Show/Season XX/file, or the file's own parent."""
    parent = path.parent
    name = parent.name.strip()
    if _is_season_folder(name):
        name = parent.parent.name.strip()
    if not name or _is_season_folder(name):
        return ""
    return name


def _show_from_parent_folders(path: Path) -> str | None:
    """When the stem has no usable show head, use Show/Season XX/file layout."""
    name = _show_folder_name(path)
    if not name:
        return None
    # Same raw-then-clean order as _usable_show_head so "Complete Series"
    # parents are rejected before TRAILING_SHOW leaves a lone "Complete".
    return _usable_show_head(name)


def _year_from_show_folder(path: Path) -> int | None:
    """Series year from a folder like Doctor Who (2005), when the file name has none."""
    name = _show_folder_name(path)
    if not name:
        return None
    return parse_request(name).year


def load_plex(path: Path) -> list[Copy]:
    return read_plex(path, lambda connection: _load_plex_rows(connection.cursor()))


def _load_plex_rows(cursor) -> list[Copy]:
    copies = []
    for title, year, width, height, file_path in cursor.execute(
        """
        SELECT mi.title, mi.year, m.width, m.height, mp.file
        FROM metadata_items mi
        JOIN media_items m ON m.metadata_item_id = mi.id AND m.deleted_at IS NULL
        JOIN media_parts mp ON mp.media_item_id = m.id AND mp.deleted_at IS NULL
        WHERE mi.deleted_at IS NULL AND mi.metadata_type = 1 AND mp.file IS NOT NULL
        """
    ):
        copies.append(
            make_copy(
                "movie", title or "", year, None, None, None,
                screen_height(width, height), file_path,
            )
        )
    for title, show, year, season, episode, width, height, file_path in cursor.execute(
        """
        SELECT episode.title, show.title, show.year, season."index",
               episode."index", m.width, m.height, mp.file
        FROM metadata_items episode
        JOIN metadata_items season ON season.id = episode.parent_id
        JOIN metadata_items show ON show.id = season.parent_id
        JOIN media_items m ON m.metadata_item_id = episode.id AND m.deleted_at IS NULL
        JOIN media_parts mp ON mp.media_item_id = m.id AND mp.deleted_at IS NULL
        WHERE episode.deleted_at IS NULL
          AND episode.metadata_type = 4
          AND mp.file IS NOT NULL
        """
    ):
        copies.append(
            make_copy(
                "episode",
                title or "",
                year,
                show,
                season,
                episode,
                screen_height(width, height),
                file_path,
            )
        )
    return copies


def _videos_from(path: Path):
    if path.is_file():
        if path.suffix.lower() in VIDEO_EXTENSIONS:
            yield path
        return
    if path.is_dir():
        yield from _walk_videos(path)


def _walk_videos(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name.lower() not in SKIP_DIRS]
        for filename in filenames:
            if Path(filename).suffix.lower() in VIDEO_EXTENSIONS:
                yield Path(dirpath) / filename


def _key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def fill_heights(copies: list[Copy], limit: int = 8) -> list[Copy]:
    """Read the video height for matched files whose names don't say it."""
    if not shutil.which("ffprobe"):
        return copies
    pending = [copy for copy in copies if not copy.height][:limit]
    if not pending:
        return copies
    heights: dict[str, int | None] = {}
    workers = min(4, len(pending))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for copy, height in zip(pending, pool.map(lambda item: probe_height(item.path), pending)):
            heights[copy.path] = height
    filled = []
    for copy in copies:
        if copy.height or copy.path not in heights:
            filled.append(copy)
            continue
        filled.append(replace(copy, height=heights[copy.path] or copy.height))
    return filled


def probe_height(path: str) -> int | None:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        from plex_queue.winproc import no_window_kwargs

        result = subprocess.run(
            [
                ffprobe, "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height", "-of", "csv=p=0", path,
            ],
            capture_output=True, text=True, timeout=20, check=False,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        log.warning("library.probe_height: handled (OSError, subprocess.TimeoutExpired)", exc_info=True)
        return None
    text = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
    parts = [part.strip() for part in text.split(",") if part.strip()]
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        return screen_height(int(parts[0]), int(parts[1]))
    if len(parts) == 1 and parts[0].isdigit():
        return screen_height(None, int(parts[0]))
    return None
