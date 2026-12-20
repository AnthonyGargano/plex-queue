from __future__ import annotations

import logging
import os
import sqlite3
import stat
import threading
import urllib.parse
import urllib.request
from pathlib import Path

from plex_queue.errors import public_error, redact_paths
from plex_queue.events import duration_ms, emit, timed
from plex_queue.fetch import TransferError
from plex_queue.ledger import elapsed_ms, utc_now_iso
from plex_queue.otel_setup import record_backlog
from plex_queue.models import pick_for_removal
from plex_queue.place import (
    SUBTITLE_EXTENSIONS,
    Label,
    cleaned_title,
    common_parent,
    confined,
    detect_show_pack_label,
    gb,
    pack_file_groups,
    parse_finished,
    plan,
    survey,
    under_roots,
)
from plex_queue.titles import parse_request
from plex_queue.boost import clear_boost_siblings
from plex_queue.upgrades import (
    path_key,
    plex_new_height,
    plex_new_is_best,
    plex_parts_by_item,
    plex_paths_known,
    plex_share_item,
    video_locals,
)

log = logging.getLogger(__name__)

_PLEX_BUSY_UPGRADES = "__plex_db_busy_upgrades__"
_PLEX_BUSY_INDEX = "__plex_db_busy_index__"


class Importer:
    def __init__(
        self,
        deluge,
        ledger,
        movie_dirs,
        show_dirs,
        margin: int,
        transport,
        plex,
        notify,
        reachable,
        library=None,
        vm_name: str = "UbuntuClean",
        free_of=None,
        interval: int = 600,
        download_roots=None,
        plex_db=None,
        min_height: int = 1080,
        library_roots=None,
        booster=None,
        buckets=None,
        subs_worker=None,
        tidy_auto=None,
    ):
        self.deluge = deluge
        self.ledger = ledger
        self.movie_dirs = list(movie_dirs)
        self.show_dirs = list(show_dirs)
        self.margin = margin
        self.transport = transport
        self.plex = plex
        self.notify = notify
        self.reachable = reachable
        self.library = library
        self.vm_name = vm_name
        self.free_of = free_of or _free_bytes
        self.interval = interval
        self.plex_db = Path(plex_db) if plex_db else None
        self.min_height = min_height
        self.library_roots = tuple(Path(root) for root in (library_roots or ()))
        self.buckets = {
            str(name): tuple(Path(path) for path in (roots or ()))
            for name, roots in (buckets or {}).items()
        }
        # Optional callable() -> str for stuck-torrent auto-boost at cycle end.
        self.booster = booster
        # Optional SubsWorker for English sidecar downloads after import.
        self.subs_worker = subs_worker
        # Optional callable() -> str: after a successful cycle, apply orphan scans only.
        self.tidy_auto = tidy_auto
        if download_roots is None:
            self.download_roots = ("/home/ttt/Downloads",)
        else:
            roots = tuple(root for root in download_roots if root)
            if not roots:
                raise ValueError("download_roots cannot be empty")
            self.download_roots = roots
        self._lock = threading.Lock()

    def serve(self, stop: threading.Event) -> None:
        if stop.wait(20):
            return
        while not stop.is_set():
            try:
                self.cycle(notify=True)
            except Exception:
                log.exception("import cycle failed")
            if stop.wait(self.interval):
                return

    def cycle(self, notify: bool = True) -> list[str]:
        with self._lock:
            notes = self._cycle()
        if notify and notes:
            self._notify(notes)
        return notes

    def label_and_import(self, needle: str, kind: str) -> str:
        with self._lock:
            text = self._apply_label(needle, kind)
            notes = self._cycle()
        return "\n\n".join(part for part in [text, *notes] if part)

    def _cycle(self) -> list[str]:
        from plex_queue.events import emit
        from plex_queue.otel_setup import span

        with span("import.cycle"):
            try:
                return self._cycle_body()
            except Exception as exc:
                # Keep partial progress (ledger flush still runs); surface a useful note
                # so /import does not only say "Something went wrong."
                log.exception("import cycle failed")
                emit("import.cycle", status="fail", error=public_error(exc))
                return [f"Import cycle stopped early: {public_error(exc)}"]
            finally:
                self.ledger.flush()

    def _cycle_body(self) -> list[str]:
        if not self.reachable():
            log.info("import skipped; %s is not reachable", self.vm_name)
            from plex_queue.events import emit

            emit("import.cycle", status="skip", reason="vm_unreachable")
            return []
        finished, hashes = self.deluge.snapshot()
        notes = []
        scan_dirs: list[Path] = []
        for info_hash, state in self.ledger.states().items():
            status = state.get("status")
            dests = _ledger_dests(state)
            if (
                dests
                and status in {"copied", "imported", "waiting_space"}
                and not state.get("scanned")
            ):
                scan_dirs.extend(Path(path) for path in dests)
            if status == "copied" and dests:
                dest = dests[0]
                if info_hash in hashes:
                    sibling_notes = clear_boost_siblings(
                        self.ledger, self.deluge, info_hash,
                    )
                    try:
                        self.deluge.remove_hash(info_hash)
                    except Exception as exc:
                        log.warning("importer.Importer._cycle_body: handled Exception", exc_info=True)
                        note = self._once(
                            info_hash,
                            "copied",
                            f"Still removing the VM copy of {dest}: {public_error(exc)}",
                            dest=dest,
                            dests=dests,
                        )
                        if note:
                            notes.append(note)
                        notes.extend(sibling_notes)
                        continue
                    self.ledger.mark(info_hash, status="imported", dest=dest, dests=dests)
                    notes.append(f"Removed the VM copy. Files are in {dest}.")
                    notes.extend(sibling_notes)
                else:
                    # Torrent vanished from Deluge without a successful remove this cycle.
                    sibling_notes = clear_boost_siblings(
                        self.ledger, self.deluge, info_hash,
                    )
                    self.ledger.mark(info_hash, status="imported", dest=dest, dests=dests)
                    note = self._once(
                        info_hash,
                        "imported",
                        f"Files are in {dest}. The torrent is gone from Deluge; "
                        "any leftover files on the VM were not removed by me.",
                        dest=dest,
                        dests=dests,
                    )
                    if note:
                        notes.append(note)
                    notes.extend(sibling_notes)
        for download in finished:
            note, folders = self._one(download)
            if note:
                notes.append(note)
            scan_dirs.extend(folders)
        if scan_dirs:
            scan_notes, refreshed = self.plex.refresh_dirs(scan_dirs)
            notes.extend(scan_notes)
            refreshed_roots = set()
            for path in refreshed:
                try:
                    refreshed_roots.add(path.resolve())
                except OSError:
                    log.debug("importer.Importer._cycle_body: handled OSError", exc_info=True)
                    continue
            for info_hash, state in self.ledger.states().items():
                dests = _ledger_dests(state)
                if not dests or state.get("scanned"):
                    continue
                try:
                    resolved = [Path(path).resolve() for path in dests]
                except OSError:
                    log.debug("importer.Importer._cycle_body: handled OSError", exc_info=True)
                    continue
                # Mixed packs store every shelf; only mark scanned when all refreshed.
                if resolved and all(path in refreshed_roots for path in resolved):
                    self.ledger.mark(info_hash, scanned=True)
            if self.library is not None:
                # Fold new files into the index; avoid a full multi-drive walk.
                # note_files keeps going from disk if Plex is busy, and records
                # that skip on library.notes instead of raising.
                was_loaded = bool(getattr(self.library, "loaded", False))
                try:
                    self.library.note_files(scan_dirs)
                except (OSError, sqlite3.Error) as exc:
                    log.warning("library note_files skipped: %s", public_error(exc))
                    skipped = True
                    reason = public_error(exc)
                    recovered = False
                else:
                    # note_files only re-reads Plex when the index is cold.
                    warmed = not was_loaded
                    skipped = warmed and any(
                        "Plex index skipped" in item
                        for item in (self.library.notes or [])
                    )
                    recovered = warmed and not skipped
                    reason = "database busy or unreadable"
                if skipped:
                    note = self._note_plex_busy(
                        _PLEX_BUSY_INDEX,
                        "Skipped refreshing the local library index this cycle — "
                        f"Plex database was busy or unreadable ({reason}).",
                    )
                    if note:
                        notes.append(note)
                elif recovered:
                    self._clear_plex_busy(_PLEX_BUSY_INDEX)
        try:
            notes.extend(self._promote_upgrades())
        except (OSError, sqlite3.Error) as exc:
            # Live Plex DB reads can fail while PMS is writing. Do not abort
            # the whole import cycle; retry next cycle, but ping only once.
            log.warning("upgrade promotion skipped: %s", public_error(exc))
            note = self._note_plex_busy(
                _PLEX_BUSY_UPGRADES,
                "Skipped upgrade checks this cycle — Plex database was busy or "
                f"unreadable ({public_error(exc)}). Will retry next cycle.",
            )
            if note:
                notes.append(note)
        self._clear_plex_busy_if_readable()
        # Retry sibling cleanup only while a boost_group remains (failed remove).
        for info_hash, state in self.ledger.states().items():
            if state.get("status") not in {"imported", "copied"}:
                continue
            if not state.get("boost_group"):
                continue
            notes.extend(
                clear_boost_siblings(self.ledger, self.deluge, info_hash)
            )
        if self.booster is not None:
            try:
                boost_note = self.booster()
            except Exception as exc:
                log.exception("auto-boost failed")
                boost_note = f"Auto-boost failed: {public_error(exc)}"
            if boost_note:
                notes.append(boost_note)
        if self.tidy_auto is not None:
            try:
                tidy_note = self.tidy_auto()
            except Exception as exc:
                # Never raise into import; orphan auto-apply failures stay in the ledger.
                log.exception("tidy.auto failed")
                tidy_note = f"tidy.auto failed: {public_error(exc)}"
            if tidy_note:
                notes.append(tidy_note)
        self._note_plex_arrivals()
        self._publish_backlog()
        # Idle upgrade backlog is for /upgrades — do not ping every timer tick.
        log.info("import cycle finished (%s note(s))", len(notes))
        from plex_queue.events import emit

        emit("import.cycle", status="ok", notes=len(notes))
        return notes

    def _one(self, download) -> tuple[str | None, list[Path]]:
        state = self.ledger.state(download.hash) or {}
        if state.get("status") == "imported":
            # Files were copied earlier, but the finished torrent is still in
            # Deluge. /import used to treat that as nothing to do.
            return self._retire_imported(download), []
        if state.get("status") == "copied" and state.get("dest"):
            # Still waiting on VM remove; only re-queue a Plex scan if the last one failed.
            folders = [] if state.get("scanned") else [Path(path) for path in _ledger_dests(state)]
            return None, folders
        self._note_download_finished(download)
        label = self.ledger.label(download.hash)
        if label is None:
            # Prefer file content over waiting when the pack is clearly TV.
            inferred = detect_show_pack_label(download)
            if inferred is not None:
                self.ledger.remember(download.hash, inferred)
                label = inferred
                log.info(
                    "import labeled %s as show from episode files (%s)",
                    download.hash[:8], inferred.title,
                )
            else:
                return self._once(
                    download.hash,
                    "waiting_label",
                    "Finished, and I don't know whether it is a movie or a show:\n"
                    f"{download.hash[:6]}  {download.name}\n"
                    f"Reply: movie {download.hash[:6]}\n"
                    f"or: show {download.hash[:6]}",
                ), []
        elif label.kind == "movie":
            # Explicit movie label must not shelve a season pack into Movies.
            inferred = detect_show_pack_label(
                download, preferred_title=label.title,
            )
            if inferred is not None:
                log.info(
                    "import relabeled %s from movie to show (%s) — episode files in torrent",
                    download.hash[:8], inferred.title,
                )
                self.ledger.remember(download.hash, inferred)
                # Drop movie upgrade target — it must not follow a show import.
                if state.get("replace_path") or state.get("upgrade_status"):
                    self.ledger.mark(
                        download.hash,
                        replace_path=None,
                        replace_height=None,
                        upgrade_status=None,
                    )
                    state = self.ledger.state(download.hash) or state
                label = inferred
                emit(
                    "import.relabel",
                    status="ok",
                    info_hash=download.hash[:16],
                    from_kind="movie",
                    to_kind="show",
                    title=inferred.title,
                )
        from plex_queue.tidy import import_dirs

        groups = pack_file_groups(download, label)
        prepared: list[tuple[Label, Path, list, str]] = []
        deferred_space: list[str] = []
        for group_label, group_files in groups:
            # replace_path only applies to the original (show/movie) label group.
            replace = state.get("replace_path") if group_label == label else None
            roots, place_name = import_dirs(
                group_label,
                download.name,
                movie_dirs=self.movie_dirs,
                show_dirs=self.show_dirs,
                buckets=self.buckets,
                library=self.library,
                replace_path=replace,
            )
            if not roots:
                return self._once(
                    download.hash,
                    "needs_detail",
                    f"No {group_label.kind} folders are configured.",
                ), []
            probe_root = Path(roots[0])
            jobs, problem = plan(
                download, group_label, probe_root, self.download_roots, files=group_files,
            )
            if problem:
                return self._once(download.hash, "needs_detail", problem), []
            needed = sum(job.size for job in jobs)
            report = survey(roots, needed, self.margin, self.free_of)
            if report.root is None:
                listed = "\n".join(report.lines)
                deferred_space.append(
                    f"{group_label.title} is ready ({gb(needed)}). "
                    f"No {place_name} drive has room for it with {gb(self.margin)} left over.\n"
                    f"{listed}"
                )
                continue
            if report.root != probe_root:
                jobs, problem = plan(
                    download, group_label, report.root, self.download_roots, files=group_files,
                )
                if problem or not jobs:
                    return self._once(
                        download.hash, "needs_detail", problem or "Nothing to copy.",
                    ), []
            elif not jobs:
                return self._once(download.hash, "needs_detail", "Nothing to copy."), []
            prepared.append((group_label, report.root, jobs, place_name))

        if not prepared:
            space_note = "\n\n".join(deferred_space) if deferred_space else "Nothing to copy."
            return self._once(
                download.hash,
                "waiting_space",
                f"{space_note}\nLeft it on the VM.",
            ), []

        all_jobs = []
        dest_bits: list[tuple[Label, str]] = []
        scan_folders: list[Path] = []
        copy_started = timed()
        placed_videos: list[Path] = []
        try:
            for group_label, group_root, jobs, _place_name in prepared:
                for job in jobs:
                    self._place(job, group_root)
                    if job.local.suffix.lower() not in SUBTITLE_EXTENSIONS:
                        placed_videos.append(Path(job.local))
                all_jobs.extend(jobs)
                dest = str(common_parent([job.local.parent for job in jobs]))
                dest_bits.append((group_label, dest))
                scan_folders.append(Path(dest))
        except (TransferError, OSError) as exc:
            # Scan whatever already landed so a mid-pack failure is not invisible to Plex.
            log.warning("importer.Importer._one: handled (TransferError, OSError)", exc_info=True)
            return self._once(
                download.hash, "failed",
                f"Could not copy {label.title}: {public_error(exc)}",
            ), list(scan_folders)

        copy_ms = duration_ms(copy_started)
        dest = dest_bits[0][1]
        dests = [group_dest for _group_label, group_dest in dest_bits]
        upgrade_fields = self._upgrade_fields(download.hash, all_jobs)
        upgrade_note = self._upgrade_owner_note(download.hash, label.title, upgrade_fields)
        moved_lines = [
            f"Moved {group_label.title} to {group_dest}."
            for group_label, group_dest in dest_bits
        ]
        self._queue_subs(placed_videos)
        # Mixed pack: some shelves fit, others do not. Keep the torrent so the
        # remaining group can import on a later cycle (already-copied files skip).
        if deferred_space:
            text = "\n".join(moved_lines)
            text = f"{text}\n" + "\n\n".join(deferred_space)
            text = f"{text}\nLeft the rest on the VM."
            if upgrade_note:
                text = f"{text}\n{upgrade_note}"
            return self._once(
                download.hash,
                "waiting_space",
                text,
                dest=dest,
                dests=dests,
                scanned=False,
                **upgrade_fields,
            ), scan_folders

        self._note_transferred(download.hash, copy_ms, video_locals(all_jobs))
        self.ledger.mark(
            download.hash,
            status="copied",
            dest=dest,
            dests=dests,
            scanned=False,
            **upgrade_fields,
        )
        sibling_notes = clear_boost_siblings(self.ledger, self.deluge, download.hash)
        try:
            self.deluge.remove_hash(download.hash)
        except Exception as exc:
            log.warning("importer.Importer._one: handled Exception", exc_info=True)
            text = "\n".join(moved_lines)
            text = f"{text}\nCopied, and it's still on the VM: {public_error(exc)}"
            if upgrade_note:
                text = f"{text}\n{upgrade_note}"
            if sibling_notes:
                text = f"{text}\n" + "\n".join(sibling_notes)
            return self._once(
                download.hash,
                "copied",
                text,
                dest=dest,
                dests=dests,
                scanned=False,
                **upgrade_fields,
            ), scan_folders
        self.ledger.mark(
            download.hash,
            status="imported",
            dest=dest,
            dests=dests,
            scanned=False,
            **upgrade_fields,
        )
        moved = "\n".join(moved_lines) + "\nRemoved the copy on the VM."
        if upgrade_note:
            moved = f"{moved}\n{upgrade_note}"
        if sibling_notes:
            moved = f"{moved}\n" + "\n".join(sibling_notes)
        return moved, scan_folders

    def _retire_imported(self, download) -> str | None:
        """Remove a finished torrent whose files are already in the library."""
        state = self.ledger.state(download.hash) or {}
        label = self.ledger.label(download.hash)
        title = label.title if label else download.name
        title = str(title or download.name).strip().rstrip(",")
        if label and label.kind == "show" and label.season:
            title = f"{title} S{int(label.season):02d}"
            if label.episode:
                title = f"{title}E{int(label.episode):02d}"
        try:
            self.deluge.remove_hash(download.hash)
        except Exception as exc:
            log.warning("importer.Importer._retire_imported: handled Exception", exc_info=True)
            return self._once(
                download.hash,
                "imported",
                f"{title} is already in the library, but I could not remove the "
                f"finished copy from Deluge: {public_error(exc)}",
            )
        return self._once(
            download.hash,
            "imported",
            f"{title} is already in the library. Removed the finished copy from Deluge.",
        )

    def _queue_subs(self, videos: list[Path]) -> None:
        worker = self.subs_worker
        if worker is None or not videos:
            return
        try:
            worker.queue_after_import(videos)
        except Exception:
            log.exception("subtitle import hook failed")

    def _place(self, job, root: Path) -> None:
        if not confined(job.local, root):
            raise TransferError(f"Refusing to write outside {root}.")
        existing = _regular_size(job.local)
        if existing is not None:
            if existing == job.size:
                return
            if job.local.suffix.lower() not in SUBTITLE_EXTENSIONS:
                raise TransferError(
                    f"{job.local.name} is already in the library at a different size."
                )
            # Fetch the new subtitle first; only then rename the old one so a
            # failed transfer does not clear the library copy.
            incoming = job.local.with_name(job.local.name + ".incoming")
            _refuse_planted_path(incoming)
            retired = None
            try:
                self.transport.fetch(job.remote, incoming, job.size)
                _require_regular_file(incoming, job.size, job.local.name)
                retired = _retire_conflicting(job.local)
                incoming.replace(job.local)
            except Exception:
                incoming.unlink(missing_ok=True)
                if (
                    retired is not None
                    and _regular_size(job.local) is None
                    and _regular_size(retired) is not None
                ):
                    retired.rename(job.local)
                raise
            _require_regular_file(job.local, job.size, job.local.name)
            if not confined(job.local, root):
                job.local.unlink(missing_ok=True)
                raise TransferError(f"Refusing to leave a file outside {root}.")
            return
        _refuse_planted_path(job.local)
        self.transport.fetch(job.remote, job.local, job.size)
        try:
            _require_regular_file(job.local, job.size, job.local.name)
        except TransferError:
            job.local.unlink(missing_ok=True)
            raise
        if not confined(job.local, root):
            job.local.unlink(missing_ok=True)
            raise TransferError(f"Refusing to leave a file outside {root}.")

    def _apply_label(self, needle: str, kind: str) -> str:
        if kind not in {"movie", "show"}:
            return "Say movie or show."
        chosen, error = pick_for_removal(self.deluge.list_torrents(), needle)
        if error or chosen is None:
            return error or "Nothing in Deluge matches that."
        parsed = parse_request(chosen.name)
        title = cleaned_title(chosen.name) or chosen.name
        self.ledger.remember(
            chosen.hash,
            Label(kind, title, parsed.year, parsed.season, parsed.episode),
        )
        return (
            f"Marked {chosen.short_id} as a {kind}: {title}. "
            "I'll move it when it has finished and a drive has room."
        )

    def _upgrade_fields(self, info_hash: str, jobs) -> dict:
        state = self.ledger.state(info_hash) or {}
        replace_path = state.get("replace_path")
        if not replace_path:
            return {}
        roots = self.library_roots or tuple(self.movie_dirs + self.show_dirs)
        if roots and not under_roots(Path(replace_path), roots):
            return {"upgrade_status": "kept", "upgrade_note": "replace_outside_roots"}
        videos = video_locals(jobs)
        if not videos:
            return {
                "upgrade_status": "needs_video",
                "upgrade_note": "no_main_video",
            }
        return {
            "new_paths": videos,
            "upgrade_status": "awaiting_plex",
        }

    def _promote_upgrades(self) -> list[str]:
        notes = []
        roots = self.library_roots or tuple(self.movie_dirs + self.show_dirs)
        awaiting = [
            (info_hash, state)
            for info_hash, state in self.ledger.states().items()
            if state.get("upgrade_status") in {
                "awaiting_import", "awaiting_plex", "needs_video",
            }
        ]
        if awaiting and (self.plex_db is None or not self.plex_db.exists()):
            note = (
                "Upgrade review is waiting, but the Plex database is missing. "
                "Set library.plex_db so I can confirm the new file before /upgrades."
            )
            once = self._once("__upgrade_plex_db__", "needs_plex_db", note)
            if once:
                notes.append(once)
            return notes
        # Best pending upgrade per old library file: digest -> measured new height.
        claimed: dict[str, tuple[str, int]] = {}
        for digest, state in self.ledger.states().items():
            if state.get("upgrade_status") != "pending":
                continue
            replace = state.get("replace_path")
            if not replace:
                continue
            height = int(state.get("new_height") or 0)
            claimed[path_key(replace)] = (digest, height)
        for info_hash, state in awaiting:
            status = state.get("upgrade_status")
            replace_path = state.get("replace_path")
            if not replace_path:
                continue
            old_key = path_key(replace_path)
            label = self.ledger.label(info_hash)
            title = label.title if label else info_hash[:6]
            if roots and not under_roots(Path(replace_path), roots):
                if not state.get("upgrade_note_sent"):
                    notes.append(
                        f"Upgrade for {title}: old file is outside library roots, "
                        "so I will not offer /drop for it."
                    )
                self.ledger.mark(
                    info_hash, upgrade_status="kept", upgrade_note_sent=True,
                )
                continue
            if not Path(replace_path).is_file():
                self.ledger.mark(info_hash, upgrade_status="gone")
                continue
            if state.get("status") not in {"imported", "copied"}:
                continue
            new_paths = list(state.get("new_paths") or [])
            # Legacy rows stored only the largest episode; expand once from dest
            # without pulling the old replace_path (still on disk until /drop).
            if state.get("dest") and len(new_paths) <= 1:
                old_key = path_key(replace_path) if replace_path else ""
                recovered = [
                    path for path in _videos_under(Path(state["dest"]))
                    if path_key(path) != old_key
                ]
                if recovered and len(recovered) > len(new_paths):
                    new_paths = recovered
                    self.ledger.mark(info_hash, new_paths=new_paths)
            if not new_paths:
                if not state.get("upgrade_note_sent"):
                    notes.append(
                        f"Upgrade for {title}: imported, but I could not find a "
                        f"main video file to confirm in Plex. "
                        f"Use /keep {info_hash[:6]} if needed."
                    )
                self.ledger.mark(
                    info_hash,
                    upgrade_status="needs_video",
                    upgrade_note_sent=True,
                )
                continue
            replace_height = state.get("replace_height")
            if isinstance(replace_height, int):
                old_height_hint = replace_height
            else:
                old_height_hint = None
            if not plex_new_is_best(
                self.plex_db,
                new_paths,
                self.min_height,
                replace_path=replace_path,
                replace_height=old_height_hint,
            ):
                # Promote import/recovery states into awaiting_plex; do not
                # relabel an already-waiting row, and never invent awaiting_plex
                # from an unrelated status.
                if status in {"awaiting_import", "needs_video"}:
                    self.ledger.mark(info_hash, upgrade_status="awaiting_plex")
                if not state.get("upgrade_mismatch_noted"):
                    known = plex_paths_known(self.plex_db, new_paths + [replace_path])
                    new_known = any(path_key(path) in known for path in new_paths)
                    old_known = path_key(replace_path) in known
                    share = plex_share_item(self.plex_db, replace_path, new_paths)
                    if new_known and not old_known:
                        notes.append(
                            f"Upgrade for {title} is stuck: the new file is in Plex, "
                            f"but the old library path is not. "
                            f"Check Plex versions, then /keep {info_hash[:6]}."
                        )
                        self.ledger.mark(
                            info_hash,
                            upgrade_status="awaiting_plex",
                            upgrade_mismatch_noted=True,
                        )
                    elif new_known and old_known and not share:
                        notes.append(
                            f"Upgrade for {title} is stuck: Plex has both files on "
                            f"different items, so I cannot confirm the upgrade. "
                            f"Merge them in Plex or /keep {info_hash[:6]}."
                        )
                        self.ledger.mark(
                            info_hash,
                            upgrade_status="awaiting_plex",
                            upgrade_mismatch_noted=True,
                        )
                    elif new_known and old_known and share:
                        measured = plex_new_height(
                            self.plex_db, new_paths, replace_path=replace_path,
                        )
                        if measured and measured >= self.min_height:
                            detail = (
                                f"Plex still prefers another version over the new "
                                f"{measured}p copy"
                            )
                        elif measured:
                            detail = (
                                f"the new copy is only {measured}p in Plex "
                                f"(need {self.min_height}p+)"
                            )
                        else:
                            detail = (
                                "Plex has not reported a usable resolution for the "
                                "new copy yet"
                            )
                        notes.append(
                            f"Upgrade for {title} is stuck: both files are on the same "
                            f"Plex item, but {detail}. "
                            f"Wait for analysis or /keep {info_hash[:6]}."
                        )
                        self.ledger.mark(
                            info_hash,
                            upgrade_status="awaiting_plex",
                            upgrade_mismatch_noted=True,
                        )
                continue
            new_height = plex_new_height(
                self.plex_db, new_paths, replace_path=replace_path,
            ) or self.min_height
            existing = claimed.get(old_key)
            if existing is not None:
                other_hash, other_height = existing
                if new_height <= other_height:
                    if not state.get("upgrade_note_sent"):
                        notes.append(
                            f"Upgrade for {title}: kept pending {other_hash[:6]} "
                            f"({other_height}p) over {info_hash[:6]} ({new_height}p) "
                            f"for the same old file."
                        )
                    self.ledger.mark(
                        info_hash, upgrade_status="gone", upgrade_note_sent=True,
                    )
                    continue
                self.ledger.mark(other_hash, upgrade_status="gone")
                notes.append(
                    f"Upgrade for {title}: replaced pending {other_hash[:6]} "
                    f"({other_height}p) with better {info_hash[:6]} ({new_height}p)."
                )
            claimed[old_key] = (info_hash, new_height)
            self.ledger.mark(
                info_hash,
                upgrade_status="pending",
                new_height=new_height,
            )
            if label and label.year:
                title = f"{title} ({label.year})"
            old_height = state.get("replace_height") or "?"
            notes.append(
                f"Upgrade ready for review: {info_hash[:6]}  {title} "
                f"({old_height}p → {new_height}p). /upgrades then /drop or /keep."
            )
        return notes

    def _upgrade_owner_note(self, info_hash: str, title: str, fields: dict) -> str | None:
        status = fields.get("upgrade_status")
        if status == "kept" and fields.get("upgrade_note") == "replace_outside_roots":
            self.ledger.mark(info_hash, upgrade_note_sent=True)
            return (
                f"Upgrade for {title}: old file is outside library roots, "
                "so I will not offer /drop for it."
            )
        if status == "needs_video":
            self.ledger.mark(info_hash, upgrade_note_sent=True)
            return (
                f"Upgrade for {title}: copied, but I could not find a main video "
                "file to confirm in Plex."
            )
        return None

    def _note_plex_busy(self, key: str, note: str) -> str | None:
        """Return ``note`` only the first time this Plex-busy outage is seen."""
        current = self.ledger.state(key) or {}
        if current.get("status") == "plex_busy" and current.get("note") == note:
            return None
        self.ledger.mark(key, status="plex_busy", note=note)
        return note

    def _clear_plex_busy(self, key: str) -> None:
        current = self.ledger.state(key) or {}
        if current.get("status") == "plex_busy":
            self.ledger.mark(key, status="ok", note="")

    def _clear_plex_busy_if_readable(self) -> None:
        """Clear skip markers only after a live Plex read actually succeeds."""
        busy = any(
            (self.ledger.state(key) or {}).get("status") == "plex_busy"
            for key in (_PLEX_BUSY_UPGRADES, _PLEX_BUSY_INDEX)
        )
        if not busy or self.plex_db is None or not Path(self.plex_db).exists():
            return
        try:
            plex_parts_by_item(Path(self.plex_db))
        except (OSError, sqlite3.Error):
            log.warning("importer.Importer._clear_plex_busy_if_readable: handled (OSError, sqlite3.Error)", exc_info=True)
            return
        self._clear_plex_busy(_PLEX_BUSY_UPGRADES)
        self._clear_plex_busy(_PLEX_BUSY_INDEX)

    def _once(self, info_hash: str, status: str, note: str, **extra) -> str | None:
        current = self.ledger.state(info_hash) or {}
        if current.get("status") == status and current.get("note") == note:
            return None
        self.ledger.mark(info_hash, status=status, note=note, **extra)
        return note

    def _insight_roots(self) -> tuple[Path, ...]:
        roots: list[Path] = []
        roots.extend(self.library_roots)
        roots.extend(self.movie_dirs)
        roots.extend(self.show_dirs)
        for group in self.buckets.values():
            roots.extend(group)
        return tuple(roots)

    def _note_download_finished(self, download) -> None:
        state = self.ledger.state(download.hash) or {}
        if not state.get("requested_at") or state.get("download_done_at"):
            return
        self.ledger.mark(download.hash, download_done_at=utc_now_iso())
        self._emit_stage("request.downloaded", download.hash, state)

    def _note_transferred(self, info_hash: str, transfer_ms: int, videos: list[str]) -> None:
        state = self.ledger.state(info_hash) or {}
        if not state.get("requested_at") or state.get("copied_at"):
            return
        roots = self._insight_roots()
        placed = [
            str(path)
            for path in videos
            if path and not Path(path).is_symlink() and roots and under_roots(Path(path), roots)
        ]
        self.ledger.mark(
            info_hash,
            copied_at=utc_now_iso(),
            insight_paths=placed,
        )
        self._emit_stage(
            "request.transferred", info_hash, state, transfer_ms=max(0, int(transfer_ms)),
        )

    def _note_plex_arrivals(self) -> None:
        """Stamp a request once every file this import wrote is in the Plex DB.

        Only the paths recorded at copy time count. An older episode already
        sitting in the same season folder must not look like this request arrived.
        """
        if self.plex_db is None or not self.plex_db.exists():
            return
        roots = self._insight_roots()
        if not roots:
            return
        pending: list[tuple[str, dict, list[str]]] = []
        paths: list[str] = []
        for digest, state in self.ledger.states().items():
            if state.get("plex_seen_at") or not state.get("requested_at") or not state.get("copied_at"):
                continue
            videos = []
            for raw in state.get("insight_paths") or []:
                path = Path(str(raw))
                if path.is_symlink() or not under_roots(path, roots):
                    continue
                videos.append(str(path))
            if not videos:
                continue
            pending.append((digest, state, videos))
            paths.extend(videos)
        if not pending:
            return
        try:
            known = plex_paths_known(self.plex_db, paths)
        except OSError as exc:
            log.warning("plex arrival check skipped: %s", public_error(exc))
            return
        for digest, state, videos in pending:
            if not all(path_key(path) in known for path in videos):
                continue
            self.ledger.mark(digest, plex_seen_at=utc_now_iso())
            self._emit_stage("request.on_plex", digest, state, files=len(videos))

    def _publish_backlog(self) -> None:
        """Count requests still downloading, or copied and not yet in Plex.

        Uses a fresh Deluge list so removals and new magnets from this cycle
        are included. A torrent that is gone and not on disk is not in flight.
        """
        try:
            torrents = self.deluge.list_torrents()
        except Exception as exc:
            log.warning("backlog gauge skipped: %s", public_error(exc))
            return
        live = {str(getattr(item, "hash", "") or "").lower() for item in torrents}
        downloading = 0
        awaiting_plex = 0
        for digest, state in self.ledger.states().items():
            if not state.get("requested_at") or state.get("plex_seen_at"):
                continue
            if state.get("status") == "failed":
                continue
            if state.get("copied_at") or state.get("status") in {"copied", "imported"}:
                awaiting_plex += 1
                continue
            if digest.lower() in live:
                downloading += 1
        record_backlog(downloading=downloading, awaiting_plex=awaiting_plex)

    def _emit_stage(self, event: str, info_hash: str, state: dict, **extra) -> None:
        label = self.ledger.label(info_hash)
        title = ""
        kind = season = episode = None
        if label is not None:
            title = _one_line(redact_paths(label.title), limit=120)
            kind = label.kind or None
            season = label.season
            episode = label.episode
        requester = state.get("requester_name")
        user_id = state.get("requested_by")
        fields = {
            "status": "ok",
            "title": title or None,
            "kind": kind,
            "season": season,
            "episode": episode,
            "torrent_id": str(info_hash)[:8],
            "user_id": int(user_id) if user_id else None,
            "requester": str(requester) if requester else None,
            "duration_ms": elapsed_ms(state.get("requested_at")),
        }
        fields.update(extra)
        emit(event, **fields)

    def _notify(self, notes: list[str]) -> None:
        try:
            self.notify("\n\n".join(notes))
        except Exception as exc:
            log.warning("owner notification failed: %s", type(exc).__name__)


def _one_line(text: str, limit: int = 80) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) > limit:
        return clean[: limit - 1] + "…"
    return clean


def _ledger_dests(state: dict) -> list[str]:
    """Library folders recorded for one import (mixed packs may have several)."""
    raw = state.get("dests")
    if isinstance(raw, list):
        found = [str(item).strip() for item in raw if str(item).strip()]
        if found:
            return found
    dest = str(state.get("dest") or "").strip()
    return [dest] if dest else []


def _refuse_planted_path(path: Path) -> None:
    """Clear a leftover regular file, but refuse symlinks before a fetch write."""
    try:
        info = path.lstat()
    except OSError:
        log.debug("importer._refuse_planted_path: handled OSError", exc_info=True)
        return
    if stat.S_ISLNK(info.st_mode):
        raise TransferError(f"Refusing to write through a symlink at {path.name}.")
    if not stat.S_ISREG(info.st_mode):
        raise TransferError(f"Refusing to overwrite a non-file at {path.name}.")
    path.unlink()


def _regular_size(path: Path) -> int | None:
    """Return size for a regular file; refuse symlinks; None if missing."""
    try:
        info = path.lstat()
    except OSError:
        log.debug("importer._regular_size: handled OSError", exc_info=True)
        return None
    if stat.S_ISLNK(info.st_mode):
        raise TransferError(f"Refusing to write through a symlink at {path.name}.")
    if not stat.S_ISREG(info.st_mode):
        raise TransferError(f"Refusing to overwrite a non-file at {path.name}.")
    return int(info.st_size)


def _require_regular_file(path: Path, size: int, label: str) -> None:
    """Post-write check with lstat so a swapped symlink cannot pass."""
    try:
        info = path.lstat()
    except OSError as exc:
        raise TransferError(f"{label} arrived incomplete.") from exc
    if stat.S_ISLNK(info.st_mode):
        raise TransferError(f"Refusing to leave a symlink at {label}.")
    if not stat.S_ISREG(info.st_mode) or int(info.st_size) != size:
        raise TransferError(f"{label} arrived incomplete.")


def _retire_conflicting(path: Path) -> Path:
    """Rename an existing file to stem_N.suffix so a newer copy can take its place."""
    stem = path.stem
    suffix = path.suffix
    n = 1
    while True:
        candidate = path.with_name(f"{stem}_{n}{suffix}")
        if not candidate.exists():
            path.rename(candidate)
            return candidate
        n += 1


def snapshot_from(status: dict):
    return parse_finished(status)


def send_telegram(token: str, chat_id: int, text: str, urlopen=None) -> None:
    if not token or not chat_id or not text:
        return
    opener = urlopen or urllib.request.urlopen
    payload = urllib.parse.urlencode({"chat_id": str(chat_id), "text": text[:4000]}).encode()
    # Bot token must live in the path for Telegram's HTTP API; never log this URL.
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        method="POST",
    )
    try:
        with opener(request, timeout=30) as response:
            response.read()
    except Exception as exc:
        # Avoid leaking the bot token via urllib's URL-bearing exceptions.
        raise RuntimeError(f"Telegram notify failed: {type(exc).__name__}") from None


def _free_bytes(path: Path) -> int:
    import shutil

    return shutil.disk_usage(path).free


def _is_sample_or_trailer(stem: str) -> bool:
    from plex_queue.place import is_sample_or_trailer

    return is_sample_or_trailer(stem)


def _videos_under(
    folder: Path,
    roots: tuple[Path, ...] | list[Path] | None = None,
    *,
    limit: int = 400,
) -> list[str]:
    """Video files under folder, largest first.

    Symlinks are skipped. When ``roots`` is set, the folder and each file must
    stay inside those library roots.
    """
    from plex_queue.upgrades import VIDEO_EXTENSIONS

    if folder.is_symlink():
        return []
    if roots is not None and (not roots or not under_roots(folder, roots)):
        return []
    if not folder.exists():
        return []
    found: list[tuple[int, str]] = []

    def keep(path: Path) -> None:
        if path.is_symlink() or path.suffix.lower() not in VIDEO_EXTENSIONS:
            return
        if _is_sample_or_trailer(path.stem):
            return
        if roots is not None and not under_roots(path, roots):
            return
        try:
            size = path.stat().st_size
        except OSError:
            log.debug("importer._videos_under.keep: handled OSError", exc_info=True)
            size = 0
        found.append((size, str(path)))

    if folder.is_file():
        keep(folder)
    else:
        skip = {"$recycle.bin", "system volume information", ".trash"}
        for dirpath, dirs, files in os.walk(folder, followlinks=False):
            dirs[:] = [
                name
                for name in dirs
                if name.casefold() not in skip and not (Path(dirpath) / name).is_symlink()
            ]
            for name in files:
                keep(Path(dirpath) / name)
                if len(found) >= limit:
                    break
            if len(found) >= limit:
                break
    found.sort(key=lambda item: item[0], reverse=True)
    return [path for _size, path in found[:limit]]
