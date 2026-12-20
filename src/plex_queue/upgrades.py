from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from plex_queue.place import confined, is_sample_or_trailer, safe_name, under_roots
from plex_queue.plexdb import read_plex
from plex_queue.titles import screen_height, video_height

log = logging.getLogger(__name__)

RECYCLE_BIN = Path("(Recycle Bin)")

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".m2ts"}


def path_key(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def plex_paths_known(
    plex_db: Path | None,
    paths: list[str] | tuple[str, ...],
) -> set[str]:
    """Normcased paths from the list that currently appear in Plex media_parts."""
    if plex_db is None or not plex_db.exists() or not paths:
        return set()
    wanted = {path_key(path) for path in paths}
    found = set()
    for parts in _plex_parts_by_item(plex_db).values():
        for file_path, _height in parts:
            if file_path in wanted:
                found.add(file_path)
    return found


def plex_share_item(
    plex_db: Path | None,
    left: str,
    right_paths: list[str] | tuple[str, ...],
) -> bool:
    """True when left and any right path appear on the same metadata item."""
    if plex_db is None or not plex_db.exists() or not left or not right_paths:
        return False
    left_key = path_key(left)
    right_keys = {path_key(path) for path in right_paths}
    for parts in _plex_parts_by_item(plex_db).values():
        keys = {path for path, _height in parts}
        if left_key in keys and keys & right_keys:
            return True
    return False


def plex_parts_by_item(plex_db: Path) -> dict[int, list[tuple[str, int | None]]]:
    """Map each Plex metadata item id to its (path_key, height) media parts.

    Opens the live Plex SQLite file read-only, including the WAL, and retries
    short lock / mid-write failures. Callers should treat ``OSError`` as
    "try again next cycle," not a hard import failure.
    """
    def _read(connection: sqlite3.Connection) -> dict[int, list[tuple[str, int | None]]]:
        rows = connection.execute(
            """
            SELECT mi.id, mp.file, m.width, m.height
            FROM media_parts mp
            JOIN media_items m ON m.id = mp.media_item_id AND m.deleted_at IS NULL
            JOIN metadata_items mi ON mi.id = m.metadata_item_id AND mi.deleted_at IS NULL
            WHERE mp.deleted_at IS NULL AND mp.file IS NOT NULL
            """
        )
        by_item: dict[int, list[tuple[str, int | None]]] = {}
        for metadata_id, file_path, width, height in rows:
            if not file_path:
                continue
            by_item.setdefault(int(metadata_id), []).append(
                (path_key(file_path), screen_height(width, height))
            )
        return by_item

    return read_plex(plex_db, _read)


# Older call sites and tests may still use the private name.
_plex_parts_by_item = plex_parts_by_item


def plex_new_height(
    plex_db: Path | None,
    new_paths: list[str] | tuple[str, ...],
    *,
    replace_path: str | None = None,
) -> int | None:
    """Best indexed height for a new path that shares the old file's Plex item."""
    if plex_db is None or not plex_db.exists() or not new_paths or not replace_path:
        return None
    wanted = {path_key(path) for path in new_paths}
    old_key = path_key(replace_path)
    by_item = _plex_parts_by_item(plex_db)
    old_items = {
        item_id
        for item_id, parts in by_item.items()
        if any(path == old_key for path, _height in parts)
    }
    best = None
    for item_id in old_items:
        for path, height in by_item.get(item_id) or []:
            if path in wanted and height and (best is None or height > best):
                best = height
    return best


def plex_new_is_best(
    plex_db: Path | None,
    new_paths: list[str] | tuple[str, ...],
    min_height: int,
    *,
    replace_path: str | None = None,
    replace_height: int | None = None,
) -> bool:
    """True when a new path shares the old file's Plex item, meets min_height, and beats the old copy."""
    if plex_db is None or not plex_db.exists() or not new_paths or not replace_path:
        return False
    wanted = {path_key(path) for path in new_paths}
    old_key = path_key(replace_path)
    by_item = _plex_parts_by_item(plex_db)
    old_items = {
        item_id
        for item_id, parts in by_item.items()
        if any(path == old_key for path, _height in parts)
    }
    if not old_items:
        return False
    floor = replace_height or 0
    for item_id in old_items:
        parts = by_item.get(item_id) or []
        old_heights = [height or 0 for path, height in parts if path == old_key]
        old_on_item = max(old_heights) if old_heights else floor
        target = max(floor, old_on_item)
        new_heights = [height for path, height in parts if path in wanted and height]
        if not new_heights:
            return False
        best_new = max(new_heights)
        if best_new < min_height or best_new <= target:
            return False
    # Every Plex item referencing the old file (including double-episode files)
    # must have a min_height+ replacement that strictly beats the old copy.
    return True


@dataclass(frozen=True)
class UpgradeCheck:
    status: str  # "waiting" | "ready"
    drops: tuple[Path, ...] = ()
    new_height: int | None = None
    indexed_count: int | None = None


@dataclass(frozen=True)
class RetireResult:
    trashed: tuple[tuple[Path, Path], ...] = ()
    failed: tuple[tuple[Path, str], ...] = ()
    settled_notes: tuple[str, ...] = ()
    refresh_dirs: tuple[Path, ...] = ()


def candidate_replace_paths(state: dict) -> list[str]:
    """Ordered, deduplicated old library file paths recorded on a ledger row."""
    seen: set[str] = set()
    out: list[str] = []
    primary = state.get("replace_path")
    raw = [primary, *(state.get("replace_paths") or ())]
    for item in raw:
        if not item:
            continue
        text = str(item)
        key = path_key(text)
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def _is_live_library_video(
    path: Path, roots: list[Path] | tuple[Path, ...],
) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return False
    if info.st_size <= 0:
        return False
    if path.suffix.lower() not in VIDEO_EXTENSIONS:
        return False
    if roots and not under_roots(path, roots):
        return False
    return True


def _beaten_height(
    by_item: dict[int, list[tuple[str, int | None]]],
    candidate: Path,
    live_new_keys: set[str],
    min_height: int,
    *,
    floor: int,
    recorded_target: bool,
) -> int | None:
    cand_key = path_key(candidate)
    if cand_key in live_new_keys:
        return None
    old_items = [
        item_id
        for item_id, parts in by_item.items()
        if any(path == cand_key for path, _height in parts)
    ]
    if not old_items:
        return None
    best_overall: int | None = None
    for item_id in old_items:
        parts = by_item.get(item_id) or []
        old_heights = [height or 0 for path, height in parts if path == cand_key]
        old_on_item = max(old_heights) if old_heights else 0
        if not recorded_target:
            # Unrecorded season-folder siblings: require Plex to have measured
            # the old file below min_height so good/unanalyzed peers stay put.
            if old_on_item <= 0 or old_on_item >= min_height:
                return None
            target = old_on_item
        else:
            inferred = floor or old_on_item
            if inferred <= 0:
                inferred = video_height(candidate.name) or 0
            target = max(floor, old_on_item, inferred)
            if target <= 0:
                # Nothing says how good the old file is (Plex has not measured it
                # and the name has no resolution): never retire it unattended.
                return None
        new_heights = [
            height for path, height in parts if path in live_new_keys and height
        ]
        if not new_heights:
            return None
        best_new = max(new_heights)
        if best_new < min_height or best_new <= target:
            return None
        if best_overall is None or best_new > best_overall:
            best_overall = best_new
    return best_overall


def confirmed_upgrade_drops(
    plex_db: Path | None,
    new_paths: list[str] | tuple[str, ...],
    min_height: int,
    *,
    replace_path: str | None = None,
    replace_paths: list[str] | tuple[str, ...] | None = None,
    replace_height: int | None = None,
    roots: list[Path] | tuple[Path, ...] = (),
    season_pack: bool = False,
    prev_indexed_count: int | None = None,
) -> UpgradeCheck:
    """Confirm new copy on disk + in Plex and list old files safe to retire."""
    if plex_db is None or not plex_db.exists() or not new_paths:
        return UpgradeCheck("waiting")
    live_new = [
        str(Path(path))
        for path in new_paths
        if _is_live_library_video(Path(path), roots)
    ]
    if not live_new:
        return UpgradeCheck("waiting")
    live_new_keys = {path_key(path) for path in live_new}
    recorded: list[Path] = []
    seen_recorded: set[str] = set()
    for raw in [replace_path, *(replace_paths or ())]:
        if not raw:
            continue
        cand = Path(str(raw))
        key = path_key(cand)
        if key in seen_recorded or key in live_new_keys:
            continue
        if not os.path.lexists(cand):
            continue
        seen_recorded.add(key)
        recorded.append(cand)
    if not recorded:
        return UpgradeCheck("waiting")

    by_item = _plex_parts_by_item(plex_db)
    primary_key = path_key(replace_path) if replace_path else ""
    beaten_recorded: list[tuple[Path, int]] = []
    for cand in recorded:
        floor = (replace_height or 0) if path_key(cand) == primary_key else 0
        height = _beaten_height(
            by_item,
            cand,
            live_new_keys,
            min_height,
            floor=floor,
            recorded_target=True,
        )
        if height is not None:
            beaten_recorded.append((cand, height))
    if not beaten_recorded:
        return UpgradeCheck("waiting")

    all_plex_keys = {
        path for parts in by_item.values() for path, _height in parts
    }
    indexed_count = sum(1 for path in live_new if path_key(path) in all_plex_keys)
    if len(live_new) > 1 and indexed_count < len(live_new):
        # Give Plex a cycle to finish scanning multi-file season packs so all
        # replaced episodes retire together instead of only the first few.
        if prev_indexed_count != indexed_count:
            return UpgradeCheck("waiting", indexed_count=indexed_count)

    confirmed = [cand for cand, _height in beaten_recorded]
    heights = [height for _cand, height in beaten_recorded]
    confirmed_keys = {path_key(cand) for cand in confirmed}

    if season_pack:
        from plex_queue.sidecars import holds_root, is_link_or_junction

        checked_dirs: set[str] = set()
        for cand in recorded:
            old_dir = cand.parent
            dir_key = path_key(old_dir)
            if dir_key in checked_dirs:
                continue
            checked_dirs.add(dir_key)
            if is_link_or_junction(old_dir):
                continue
            if roots and (holds_root(old_dir, roots) or not under_roots(old_dir, roots)):
                continue
            try:
                entries = sorted(os.scandir(old_dir), key=lambda entry: entry.name.casefold())
            except OSError:
                log.debug("upgrades.confirmed_upgrade_drops: scandir failed", exc_info=True)
                continue
            for entry in entries:
                sib = Path(entry.path)
                sib_key = path_key(sib)
                if sib_key in confirmed_keys or sib_key in live_new_keys:
                    continue
                if sib.suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                if is_sample_or_trailer(sib.stem):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                    continue
                height = _beaten_height(
                    by_item,
                    sib,
                    live_new_keys,
                    min_height,
                    floor=0,
                    recorded_target=False,
                )
                if height is not None:
                    confirmed.append(sib)
                    confirmed_keys.add(sib_key)
                    heights.append(height)

    return UpgradeCheck(
        status="ready",
        drops=tuple(confirmed),
        new_height=max(heights),
        indexed_count=indexed_count,
    )


def retire_replaced_files(
    drops: list[Path] | tuple[Path, ...],
    new_paths: list[str] | tuple[str, ...],
    trash_dir: Path | None,
    roots: list[Path] | tuple[Path, ...],
    *,
    title: str = "",
    year: int | None = None,
    recycle: bool | None = None,
) -> RetireResult:
    """Send replaced lower-quality video(s) to Recycle Bin/trash and settle junk-only old folders."""
    from plex_queue.sidecars import (
        holds_root,
        inventory,
        is_link_or_junction,
        matched_subtitles,
        settle_folder,
    )

    new_keys = {path_key(path) for path in new_paths if path}
    new_dir_keys = {path_key(Path(path).parent) for path in new_paths if path}
    trashed: list[tuple[Path, Path]] = []
    failed: list[tuple[Path, str]] = []
    for old_file in drops:
        if path_key(old_file) in new_keys:
            continue
        if not os.path.lexists(old_file):
            continue
        try:
            dest = move_to_trash(
                old_file,
                trash_dir,
                roots,
                title=title,
                year=year,
                recycle=recycle,
            )
        except OSError as exc:
            log.warning("upgrades.retire_replaced_files: could not trash %s", old_file, exc_info=True)
            failed.append((old_file, str(exc)))
            continue
        trashed.append((old_file, dest))

    old_dirs: list[Path] = []
    seen_dirs: set[str] = set()
    for src, _dest in trashed:
        key = path_key(src.parent)
        if key in seen_dirs:
            continue
        seen_dirs.add(key)
        old_dirs.append(src.parent)

    settled_notes: list[str] = []
    if trashed and not failed and roots:
        for old_dir in old_dirs:
            if path_key(old_dir) in new_dir_keys:
                continue
            if (
                not os.path.lexists(old_dir)
                or holds_root(old_dir, roots)
                or not under_roots(old_dir, roots)
                or is_link_or_junction(old_dir)
            ):
                continue
            inv = inventory(old_dir)
            if inv.truncated or inv.videos or inv.unknown:
                continue
            trashed_in_dir = [
                src for src, _dest in trashed
                if path_key(src.parent) == path_key(old_dir)
            ]
            accounted = matched_subtitles(
                trashed_in_dir,
                list(inv.subtitles),
                solo=(len(trashed_in_dir) == 1),
            )
            settled_notes.extend(
                settle_folder(
                    old_dir,
                    roots,
                    trash_dir,
                    recycle=recycle,
                    accounted=accounted,
                )
            )

    return RetireResult(
        trashed=tuple(trashed),
        failed=tuple(failed),
        settled_notes=tuple(settled_notes),
        refresh_dirs=tuple(old_dirs),
    )


def video_locals(jobs) -> list[str]:
    """Main video path(s) from import jobs; skip samples/trailers.

    Season packs include every episode so upgrade confirmation can match the
    old library episode, not only the largest file in the folder.
    """
    candidates = []
    for job in jobs:
        path = Path(job.local)
        if path.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        if is_sample_or_trailer(path.stem):
            continue
        candidates.append((int(getattr(job, "size", 0) or 0), str(path)))
    if not candidates:
        return []
    candidates.sort(key=lambda item: item[0], reverse=True)
    return [path for _size, path in candidates]


def merge_trash_paths(state: dict, trashed) -> list[str]:
    """Keep earlier trash destinations when a retry moves more files."""
    merged = [str(path) for path in (state.get("trash_paths") or [])]
    merged.extend(str(dest) for _src, dest in trashed)
    return list(dict.fromkeys(merged))


def trash_path(
    source: Path,
    trash_dir: Path,
    *,
    title: str = "",
    year: int | None = None,
) -> Path:
    trash_dir.mkdir(parents=True, exist_ok=True)
    label = safe_name(title) if title else safe_name(source.stem)
    if year:
        label = f"{label} ({year})"
    base = f"{label} — {safe_name(source.name)}"
    dest = trash_dir / base
    if os.path.lexists(dest):
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dest = trash_dir / f"{label} — {stamp} — {safe_name(source.name)}"
        counter = 2
        while os.path.lexists(dest):
            dest = trash_dir / f"{label} — {stamp}_{counter} — {safe_name(source.name)}"
            counter += 1
    if not confined(dest, trash_dir):
        raise OSError("Trash destination left the trash folder.")
    return dest


def move_to_trash(
    source: Path,
    trash_dir: Path | None,
    roots: list[Path] | tuple[Path, ...],
    *,
    title: str = "",
    year: int | None = None,
    recycle: bool | None = None,
) -> Path:
    """Move an old library file out of the way after a confirmed upgrade.

    When ``trash_dir`` is set (or ``recycle=False``) the file is moved into that
    folder, which can never delete it. Only on Windows with no ``trash_dir`` does
    the default fall back to the Recycle Bin: send2trash runs with confirmations
    off, so a file the bin cannot hold may be deleted permanently.
    """
    _assert_safe_library_file(source, roots)
    use_recycle = (
        sys.platform == "win32" and trash_dir is None if recycle is None else recycle
    )
    if use_recycle:
        _assert_safe_library_file(source, roots)
        _send_to_recycle_bin(source)
        return RECYCLE_BIN
    if trash_dir is None:
        raise OSError(
            "Set import.trash_dir so old copies can be moved aside "
            "(required for automatic drops)."
        )
    dest = trash_path(source, trash_dir, title=title, year=year)
    _assert_safe_library_file(source, roots)
    shutil.move(str(source), str(dest))
    if not confined(dest, trash_dir):
        # Extremely defensive: if something rewrote the path, do not leave it.
        raise OSError("Trash move escaped the trash folder.")
    return dest


def _assert_safe_library_file(
    source: Path,
    roots: list[Path] | tuple[Path, ...],
) -> None:
    """Reject symlinks and paths outside roots immediately before a trash move.

    Uses lstat so a planted symlink is refused before under_roots() would
    follow it via resolve(). Call again right before send2trash/shutil.move.
    """
    try:
        info = source.lstat()
    except OSError as exc:
        raise OSError("Old library file is missing.") from exc
    if stat.S_ISLNK(info.st_mode):
        raise OSError("Refusing to move a symlink.")
    if not stat.S_ISREG(info.st_mode):
        raise OSError("Refusing to move a non-regular library path.")
    if not under_roots(source, roots):
        raise OSError("Refusing to move a file outside the library roots.")


def _send_to_recycle_bin(path: Path) -> None:
    try:
        from send2trash import send2trash
    except ImportError as exc:
        raise OSError(
            "Send2Trash is not installed; cannot use the Recycle Bin."
        ) from exc
    # Resolve only after symlink rejection so we do not follow a planted link.
    send2trash(os.fspath(path))
    if os.path.lexists(path):
        raise OSError("Recycle Bin move did not remove the library file.")
