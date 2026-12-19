"""English OpenSubtitles sidecar worker for library videos."""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from plex_queue.config import OpenSubtitlesConfig
from plex_queue.opensubtitles import (
    OpenSubtitlesClient,
    OpenSubtitlesError,
    movie_hash,
    pick_best,
)
from plex_queue.place import (
    SUBTITLE_EXTENSIONS,
    VIDEO_EXTENSIONS,
    cleaned_title,
    confined,
    under_roots,
)
from plex_queue.plexdb import read_plex
from plex_queue.signed_state import read_signed_json, write_signed_json
from plex_queue.titles import parse_request
from plex_queue.upgrades import path_key

log = logging.getLogger(__name__)

_EN_LANGS = frozenset({"en", "eng", "english"})
_SKIP_DIRS = frozenset({
    "_trash", "trash", "$recycle.bin", "recycle.bin", "extras", "extra",
    "featurettes", "samples", "sample", "subs", "subtitles",
})
_MAX_FAILS = 3
_PLEX_ENGLISH_TTL = 60.0
_plex_english_cache: tuple[float, str, frozenset[str] | None] | None = None


@dataclass(frozen=True)
class SubsResult:
    status: str  # downloaded | skipped | failed
    detail: str
    path: str = ""


class SubsWorker:
    def __init__(
        self,
        config: OpenSubtitlesConfig,
        roots: tuple[Path, ...] | list[Path],
        plex_db: Path | None,
        state_path: Path,
        secret: str,
        *,
        client: OpenSubtitlesClient | None = None,
        sleep=time.sleep,
    ):
        self.config = config
        self.roots = tuple(Path(root) for root in roots)
        self.plex_db = Path(plex_db) if plex_db else None
        self.state_path = Path(state_path)
        self.secret = secret
        self.client = client or OpenSubtitlesClient(config)
        self._sleep = sleep
        self._lock = threading.Lock()
        self._priority: list[str] = []
        self._state = self._load_state()

    def serve(self, stop: threading.Event) -> None:
        if stop.wait(45):
            return
        while not stop.is_set():
            try:
                self.cycle()
            except Exception:
                log.exception("subtitle cycle failed")
            if stop.wait(self.config.every_seconds):
                return

    def cycle(self, limit: int | None = None) -> list[SubsResult]:
        with self._lock:
            return self._cycle(limit=limit)

    def queue_after_import(self, paths: list[Path] | tuple[Path, ...]) -> None:
        """Best-effort: prioritize just-imported videos (non-fatal)."""
        with self._lock:
            for path in paths:
                try:
                    resolved = Path(path)
                    if resolved.suffix.lower() not in VIDEO_EXTENSIONS:
                        continue
                    if not under_roots(resolved, self.roots):
                        continue
                    key = path_key(resolved)
                    if key and key not in self._priority:
                        self._priority.append(key)
                except OSError:
                    log.debug("subs.SubsWorker.queue_after_import: handled OSError", exc_info=True)
                    continue
            # Process a small burst immediately so new imports get subs soon.
            try:
                self._cycle(limit=min(2, self.config.batch_size))
            except Exception:
                log.exception("subtitle import hook failed")

    def status_text(self) -> str:
        with self._lock:
            stats = self._state.get("stats") or {}
            remaining = self.client.remaining_downloads
            lines = [
                "OpenSubtitles English sidecars",
                f"Downloaded: {int(stats.get('downloaded') or 0)}",
                f"Skipped: {int(stats.get('skipped') or 0)}",
                f"Failed: {int(stats.get('failed') or 0)}",
                f"Priority queue: {len(self._priority)}",
                f"Batch size: {self.config.batch_size} / every {self.config.every_seconds // 60}m",
            ]
            if remaining is not None:
                lines.append(f"API downloads remaining today: {remaining}")
            return "\n".join(lines)

    def _cycle(self, limit: int | None = None) -> list[SubsResult]:
        # Stale remaining=0 from a prior quota hit must not freeze the worker
        # until process restart — clear at cycle start and rediscover via download.
        if self.client.remaining_downloads == 0:
            self.client.remaining_downloads = None
        batch = self.config.batch_size if limit is None else max(1, int(limit))
        results: list[SubsResult] = []
        # Peek only — do not dequeue priority / advance cursor until processed.
        candidates, from_priority = self._select_candidates(batch)
        processed: list[str] = []
        for video in candidates:
            if self.client.remaining_downloads == 0:
                break
            result = self.ensure_english(video)
            results.append(result)
            self._record(result)
            key = path_key(video)
            if result.status == "failed" and _quota_or_auth_failure(result.detail):
                # Global quota/auth — stop; leave this and later candidates.
                break
            if (
                result.status == "failed"
                and _retryable_title_failure(result.detail)
                and key in from_priority
            ):
                # Keep hot but rotate so a sticky 5xx cannot monopolize the head.
                self._priority = [item for item in self._priority if item != key] + [key]
                continue
            processed.append(key)
        if processed:
            done = set(processed)
            self._priority = [key for key in self._priority if key not in done]
            # Advance library cursor only for scan picks, not import-priority ones.
            for key in reversed(processed):
                if key not in from_priority:
                    self._state["cursor"] = key
                    break
        self._save_state()
        return results

    def ensure_english(self, video: Path) -> SubsResult:
        path = Path(video)
        key = path_key(path)
        try:
            if not under_roots(path, self.roots):
                return SubsResult("failed", "Path is outside library roots.", key)
            if has_english_sub(path, self.plex_db):
                return SubsResult("skipped", "English subtitle already present.", key)
            dest = subtitle_dest(path)
            if not under_roots(dest, self.roots):
                return SubsResult("failed", "Subtitle path is outside library roots.", key)
            root = _owning_root(path, self.roots)
            if root is None or not confined(dest, root):
                return SubsResult("failed", "Subtitle path escapes its library root.", key)
            # Refuse planted symlink destinations before burning API quota.
            try:
                existing = dest.lstat()
            except FileNotFoundError:
                log.debug("subs.SubsWorker.ensure_english: handled FileNotFoundError", exc_info=True)
                existing = None
            if existing is not None and (
                stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode)
            ):
                return SubsResult(
                    "failed",
                    "Refusing to replace a non-regular subtitle path.",
                    key,
                )
            partial = dest.with_name(dest.name + ".part")
            try:
                part_info = partial.lstat()
            except FileNotFoundError:
                log.debug("subs.SubsWorker.ensure_english: handled FileNotFoundError", exc_info=True)
                part_info = None
            if part_info is not None and (
                stat.S_ISLNK(part_info.st_mode) or not stat.S_ISREG(part_info.st_mode)
            ):
                return SubsResult(
                    "failed",
                    "Refusing to write through a subtitle .part symlink.",
                    key,
                )

            hit = self._find_hit(path)
            if hit is None:
                return SubsResult("failed", "No English subtitle found.", key)
            payload = self.client.download(hit.file_id)
            if not payload or not payload.strip():
                return SubsResult("failed", "Empty subtitle download.", key)
            _write_sidecar(dest, payload)
            return SubsResult("downloaded", f"Wrote {dest.name}", key)
        except OpenSubtitlesError as exc:
            log.warning("subs.SubsWorker.ensure_english: handled OpenSubtitlesError", exc_info=True)
            return SubsResult("failed", str(exc), key)
        except OSError as exc:
            log.warning("subs.SubsWorker.ensure_english: handled OSError", exc_info=True)
            return SubsResult("failed", f"Filesystem error: {exc}", key)

    def _find_hit(self, video: Path):
        languages = self.config.languages
        digest = movie_hash(video)
        if digest:
            hits = self.client.search(languages=languages, moviehash=digest)
            best = pick_best(hits, languages)
            if best is not None:
                return best
        query, year, season, episode = _query_from_path(video)
        if not query:
            return None
        hits = self.client.search(
            languages=languages,
            query=query,
            year=year,
            season=season,
            episode=episode,
        )
        return pick_best(hits, languages)

    def _select_candidates(self, batch: int) -> tuple[list[Path], set[str]]:
        """Pick up to ``batch`` videos without mutating priority or cursor.

        Returns ``(candidates, keys_from_priority)``.
        """
        chosen: list[Path] = []
        seen: set[str] = set()
        from_priority: set[str] = set()
        dead_priority: list[str] = []
        for key in self._priority:
            path = _path_from_key(key)
            if path is None or not path.is_file():
                dead_priority.append(key)
                continue
            if self._too_many_fails(key) or has_english_sub(path, self.plex_db):
                dead_priority.append(key)
                continue
            if len(chosen) >= batch:
                continue
            chosen.append(path)
            seen.add(key)
            from_priority.add(key)
        if dead_priority:
            drop = set(dead_priority)
            self._priority = [key for key in self._priority if key not in drop]

        cursor = str(self._state.get("cursor") or "")
        videos = list(iter_library_videos(self.roots))
        if not videos:
            return chosen, from_priority
        videos.sort(key=lambda item: path_key(item))
        start = 0
        if cursor:
            for index, item in enumerate(videos):
                if path_key(item) > cursor:
                    start = index
                    break
            else:
                start = 0
        ordered = videos[start:] + videos[:start]
        for video in ordered:
            if len(chosen) >= batch:
                break
            key = path_key(video)
            if key in seen:
                continue
            if self._too_many_fails(key):
                continue
            if has_english_sub(video, self.plex_db):
                continue
            chosen.append(video)
            seen.add(key)
        return chosen, from_priority

    def _too_many_fails(self, key: str) -> bool:
        failed = (self._state.get("failed") or {}).get(key) or {}
        return int(failed.get("count") or 0) >= _MAX_FAILS

    def _record(self, result: SubsResult) -> None:
        stats = dict(self._state.get("stats") or {})
        stats[result.status] = int(stats.get(result.status) or 0) + 1
        self._state["stats"] = stats
        if not result.path:
            return
        failed = dict(self._state.get("failed") or {})
        if result.status == "failed":
            # Quota/auth and retryable CDN/5xx are not permanent blacklists.
            if (
                not _quota_or_auth_failure(result.detail)
                and not _retryable_title_failure(result.detail)
            ):
                row = dict(failed.get(result.path) or {})
                row["count"] = int(row.get("count") or 0) + 1
                row["detail"] = result.detail[:200]
                failed[result.path] = row
        elif result.status in {"downloaded", "skipped"}:
            failed.pop(result.path, None)
        self._state["failed"] = failed

    def _load_state(self) -> dict:
        raw = read_signed_json(self.state_path, self.secret, label="subs state")
        return {
            "cursor": str(raw.get("cursor") or ""),
            "failed": dict(raw.get("failed") or {}),
            "stats": dict(raw.get("stats") or {}),
        }

    def _save_state(self) -> None:
        write_signed_json(
            self.state_path,
            {
                "cursor": self._state.get("cursor") or "",
                "failed": self._state.get("failed") or {},
                "stats": self._state.get("stats") or {},
            },
            self.secret,
        )


def subtitle_dest(video: Path) -> Path:
    return video.with_name(video.stem + ".en.srt")


def has_english_sub(video: Path, plex_db: Path | None) -> bool:
    if _sidecar_english(video):
        return True
    if plex_db is None:
        return False
    # Unknown (DB busy) counts as covered so a blip cannot spend quota.
    known = _plex_has_english(video, plex_db)
    return True if known is None else known


def iter_library_videos(roots: tuple[Path, ...] | list[Path]):
    for root in roots:
        root = Path(root)
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                name for name in dirnames if name.lower() not in _SKIP_DIRS
            ]
            for filename in filenames:
                if Path(filename).suffix.lower() in VIDEO_EXTENSIONS:
                    yield Path(dirpath) / filename


def _sidecar_english(video: Path) -> bool:
    folder = video.parent
    stem_cf = video.stem.casefold()
    try:
        names = list(folder.iterdir())
    except OSError:
        log.debug("subs._sidecar_english: handled OSError", exc_info=True)
        return False
    for item in names:
        try:
            info = item.lstat()
        except OSError:
            log.debug("subs._sidecar_english: handled OSError", exc_info=True)
            continue
        # Symlink "sidecars" are not trusted English coverage.
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            continue
        if item.suffix.lower() not in SUBTITLE_EXTENSIONS:
            continue
        # item.stem is "Movie" for Movie.srt, or "Movie.en" for Movie.en.srt
        lower = item.stem.casefold()
        if lower == stem_cf:
            return True
        if not lower.startswith(stem_cf + "."):
            continue
        tags = lower[len(stem_cf) + 1 :].split(".")
        if any(tag in _EN_LANGS for tag in tags):
            return True
    return False


def _plex_has_english(video: Path, plex_db: Path) -> bool | None:
    if not plex_db.is_file():
        return False
    keys = _plex_english_keys(plex_db)
    if keys is None:
        return None
    return path_key(video) in keys


def _plex_english_keys(plex_db: Path) -> frozenset[str] | None:
    """Paths Plex already lists with an English subtitle stream.

    Cached briefly so a subtitle cycle does not reopen the live DB per video.
    ``None`` means the DB could not be read.
    """
    global _plex_english_cache
    now = time.monotonic()
    cache_key = str(plex_db)
    cached = _plex_english_cache
    if cached is not None:
        stamped, key, value = cached
        if key == cache_key and now - stamped < _PLEX_ENGLISH_TTL:
            return value
    try:
        rows = read_plex(
            plex_db,
            lambda conn: conn.execute(
                """
                SELECT mp.file,
                       COALESCE(ms.language, ''),
                       COALESCE(ms.language_code, '')
                FROM media_streams AS ms
                JOIN media_parts AS mp ON mp.id = ms.media_part_id
                WHERE ms.stream_type = 3
                """
            ).fetchall(),
        )
    except (OSError, sqlite3.Error):
        log.warning("subs._plex_english_keys: handled (OSError, sqlite3.Error)", exc_info=True)
        _plex_english_cache = (now, cache_key, None)
        return None
    found: set[str] = set()
    for file_path, language, code in rows:
        if _is_english_tag(language) or _is_english_tag(code):
            found.add(path_key(file_path or ""))
    value = frozenset(found)
    _plex_english_cache = (now, cache_key, value)
    return value


def _is_english_tag(value: str) -> bool:
    text = str(value or "").strip().lower().replace("_", "-")
    if not text:
        return False
    if text in _EN_LANGS:
        return True
    # IETF tags like en-US / eng-GB.
    head = text.split("-", 1)[0]
    return head in _EN_LANGS


def _query_from_path(video: Path) -> tuple[str | None, int | None, int | None, int | None]:
    """Best-effort title/year/season/episode from folder + filename."""
    # Prefer show folder for episodes: .../Show Name/Season 01/file.mkv
    parts = list(video.parts)
    request = parse_request(video.stem)
    title = cleaned_title(video.stem) or None
    year = request.year
    season = request.season
    episode = request.episode
    if season is not None and len(parts) >= 3:
        show_folder = parts[-3]
        folder_title = cleaned_title(show_folder)
        if folder_title:
            title = folder_title
    elif len(parts) >= 2:
        parent = parts[-2]
        # Movie folders look like "Title (2019)".
        folder_req = parse_request(parent)
        folder_title = cleaned_title(parent)
        if folder_title:
            title = folder_title
            year = year or folder_req.year
            match = re.search(r"\((\d{4})\)\s*$", parent)
            if match and year is None:
                year = int(match.group(1))
    if not title:
        return None, year, season, episode
    return title, year, season, episode


def _owning_root(path: Path, roots: tuple[Path, ...] | list[Path]) -> Path | None:
    for root in roots:
        root = Path(root)
        if confined(path, root):
            return root
    return None


def _path_from_key(key: str) -> Path | None:
    text = str(key or "").strip()
    if not text:
        return None
    return Path(text)


def _write_sidecar(dest: Path, payload: bytes) -> None:
    """Exclusive create of a regular .en.srt; refuse symlinks."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + ".part")
    _prepare_partial(partial)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if nofollow:
        flags |= nofollow
    handle = None
    try:
        fd = os.open(os.fspath(partial), flags, 0o644)
        handle = os.fdopen(fd, "wb")
        handle.write(payload)
        handle.close()
        handle = None
        info = partial.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise OSError("Refusing to finish a non-regular subtitle .part path.")
        # Dest must not be a symlink either.
        try:
            existing = dest.lstat()
        except FileNotFoundError:
            log.debug("subs._write_sidecar: handled FileNotFoundError", exc_info=True)
            existing = None
        if existing is not None:
            if stat.S_ISLNK(existing.st_mode):
                raise OSError("Refusing to replace a subtitle symlink.")
            if not stat.S_ISREG(existing.st_mode):
                raise OSError("Refusing to replace a non-regular subtitle path.")
            dest.unlink()
        partial.replace(dest)
        final = dest.lstat()
        if stat.S_ISLNK(final.st_mode) or not stat.S_ISREG(final.st_mode):
            dest.unlink(missing_ok=True)
            raise OSError("Refusing to leave a non-regular subtitle path.")
    except Exception:
        if handle is not None:
            try:
                handle.close()
            except OSError:
                log.warning("subs._write_sidecar: handled OSError", exc_info=True)
                pass
        partial.unlink(missing_ok=True)
        raise


def _quota_or_auth_failure(detail: str) -> bool:
    """Global limits — stop the batch and retry later without blacklisting."""
    text = (detail or "").casefold()
    markers = (
        "rate limit",
        "authentication failed",
        "downloads remaining",
        "quota",
        "try again later",
        "request failed (401)",
        "request failed (403)",
        "request failed (406)",
        "request failed (429)",
    )
    return any(marker in text for marker in markers)


def _retryable_title_failure(detail: str) -> bool:
    """Per-title 5xx/network blips — skip for now, do not blacklist."""
    text = (detail or "").casefold()
    if "network error" in text:
        return True
    # Only server errors; CDN 4xx (404 etc.) are permanent-ish.
    if "request failed (5" in text or "file download failed (5" in text:
        return True
    return False


def _prepare_partial(partial: Path) -> None:
    try:
        info = partial.lstat()
    except FileNotFoundError:
        log.debug("subs._prepare_partial: handled FileNotFoundError", exc_info=True)
        return
    if stat.S_ISLNK(info.st_mode):
        raise OSError("Refusing to write through a subtitle .part symlink.")
    if not stat.S_ISREG(info.st_mode):
        raise OSError("Refusing to write a non-regular subtitle .part path.")
    partial.unlink()
