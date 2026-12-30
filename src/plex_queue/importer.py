from __future__ import annotations

import logging
import os
import sqlite3
import stat
import threading
import urllib.parse
import urllib.request
from dataclasses import replace
from pathlib import Path

from plex_queue.errors import public_error, redact_paths
from plex_queue.events import duration_ms, emit, timed
from plex_queue.fetch import TransferError
from plex_queue.ledger import elapsed_ms, upgrade_claim_is_stale, utc_now_iso
from plex_queue.models import bucket, pick_for_removal
from plex_queue.otel_setup import record_awaiting_plex, record_backlog, record_deluge
from plex_queue.place import (
    SUBTITLE_EXTENSIONS,
    Label,
    cleaned_title,
    common_parent,
    confined,
    detect_show_pack_label,
    gb,
    infer_show_year,
    pack_file_groups,
    parse_finished,
    plan,
    survey,
    under_roots,
)
from plex_queue.identity import (
    replace_path_confirms_series,
    series_identity_ready,
)
from plex_queue.titles import parse_request, phrase_match, series_year, tokenize
from plex_queue.boost import clear_boost_siblings
from plex_queue.upgrades import (
    RECYCLE_BIN,
    merge_trash_paths,
    candidate_replace_paths,
    confirmed_upgrade_drops,
    path_key,
    plex_new_height,
    plex_parts_by_item,
    plex_paths_known,
    plex_share_item,
    retire_replaced_files,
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
        trash_dir=None,
        auto_drop_upgrades: bool = True,
        recycle: bool | None = None,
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
        self.trash_dir = Path(trash_dir) if trash_dir else None
        self.auto_drop_upgrades = bool(auto_drop_upgrades)
        self.recycle = recycle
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

    def label_and_import(self, needle: str, kind: str, year: int | None = None) -> str:
        with self._lock:
            text = self._apply_label(needle, kind, year=year)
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
                self._flush_quietly()

    def _cycle_body(self) -> list[str]:
        if not self.reachable():
            # Already-transferred upgrades only need local Plex + local drives.
            local_notes: list[str] = []
            if self._has_post_import_upgrades():
                local_notes.extend(self._run_upgrade_checks())
            if not local_notes:
                log.info("import skipped; %s is not reachable", self.vm_name)
                emit("import.cycle", status="skip", reason="vm_unreachable")
                self._note_plex_arrivals()
                self._publish_backlog()
                return []
            emit("import.cycle", status="ok", notes=len(local_notes), reason="local_upgrades_only")
            self._note_plex_arrivals()
            self._publish_backlog()
            return local_notes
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
        notes.extend(self._run_upgrade_checks())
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
                if (
                    state.get("replace_path")
                    or state.get("replace_paths")
                    or state.get("upgrade_status")
                ):
                    self.ledger.mark(
                        download.hash,
                        replace_path=None,
                        replace_paths=None,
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

        if label.kind == "show" and not label.year:
            inferred_year = self._infer_label_year(download.name, label.title)
            if inferred_year:
                label = replace(label, year=inferred_year)
                self.ledger.remember(download.hash, label)
        if (
            label.kind == "show"
            and label.year
            and not series_identity_ready(
                label.year, download.name, ledger_year=label.year,
            )
        ):
            return self._once(
                download.hash,
                "needs_detail",
                f"Finished, but I cannot confirm that {download.name} is "
                f"{label.title} ({label.year}). Left it in Deluge.",
            ), []
        groups = pack_file_groups(download, label)
        prepared: list[tuple[Label, Path, list, str]] = []
        deferred_space: list[str] = []
        for group_label, group_files in groups:
            # replace_path only applies to the original (show/movie) label group.
            replace_path = state.get("replace_path") if group_label == label else None
            if replace_path and not self._replace_path_confirms_label(group_label, replace_path):
                replace_path = None
            roots, place_name = import_dirs(
                group_label,
                download.name,
                movie_dirs=self.movie_dirs,
                show_dirs=self.show_dirs,
                buckets=self.buckets,
                library=self.library,
                replace_path=replace_path,
            )
            if not roots:
                return self._once(
                    download.hash,
                    "needs_detail",
                    f"No {group_label.kind} folders are configured.",
                ), []
            probe_root = Path(roots[0])
            allow_yearless = self._allow_yearless_show_folder(group_label, probe_root)
            jobs, problem = plan(
                download, group_label, probe_root, self.download_roots, files=group_files,
                library_roots=roots,
                allow_yearless=allow_yearless,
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
                allow_yearless = self._allow_yearless_show_folder(
                    group_label, report.root,
                )
                jobs, problem = plan(
                    download, group_label, report.root, self.download_roots, files=group_files,
                    library_roots=roots,
                    allow_yearless=allow_yearless,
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

    def _infer_label_year(self, name: str, title: str) -> int | None:
        return infer_show_year(name, title)

    def _allow_yearless_show_folder(self, label: Label, root: Path | None = None) -> bool:
        """Reuse Title/ on this drive only with affirmative evidence for that folder."""
        if (
            self.library is None
            or label.kind != "show"
            or not label.year
            or root is None
        ):
            return False
        copies = self.library.find_if_loaded(
            parse_request(label.title),
        )
        if not copies and not getattr(self.library, "loaded", False):
            try:
                self.library.ensure_fresh()
            except (OSError, sqlite3.Error):
                return False
            copies = self.library.find_if_loaded(parse_request(label.title))
        from plex_queue.identity import copy_confirms_series_year
        from plex_queue.library import _year_from_show_folder
        from plex_queue.place import under_roots

        want = tuple(tokenize(label.title))
        confirmed_yearless = False
        root = Path(root)
        for copy in copies or ():
            if not copy.path or not under_roots(Path(copy.path), (root,)):
                continue
            raw = copy.show if copy.kind == "episode" else copy.title
            tokens = copy.tokens or tuple(tokenize(raw or ""))
            if want and tokens and not phrase_match(want, list(tokens)):
                continue
            folder_year = _year_from_show_folder(Path(copy.path))
            if folder_year is not None:
                continue
            if not copy_confirms_series_year(label.year, copy):
                return False
            confirmed_yearless = True
        return confirmed_yearless

    def _replace_path_confirms_label(self, label: Label, replace_path: str) -> bool:
        """Refuse a persisted replace path that is not the labeled series."""
        if label.kind != "show" or not label.year or not replace_path:
            return True
        return replace_path_confirms_series(
            label.year,
            replace_path,
            library=self.library,
            title=label.title,
            season=label.season,
            episode=label.episode,
        )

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

    def _apply_label(self, needle: str, kind: str, year: int | None = None) -> str:
        if kind not in {"movie", "show"}:
            return "Say movie or show."
        chosen, error = pick_for_removal(self.deluge.list_torrents(), needle)
        if error or chosen is None:
            return error or "Nothing in Deluge matches that."
        parsed = parse_request(chosen.name)
        title = cleaned_title(chosen.name) or chosen.name
        inferred = parsed.year if kind == "movie" else (
            series_year(chosen.name) or self._infer_label_year(chosen.name, title)
        )
        if year and inferred and int(year) != int(inferred):
            return (
                f"{chosen.short_id} already names {inferred}, "
                f"so I did not label it as {year}."
            )
        resolved = int(year) if year else inferred
        self.ledger.remember(
            chosen.hash,
            Label(kind, title, resolved, parsed.season, parsed.episode),
        )
        shown = f"{title} ({resolved})" if resolved else title
        return (
            f"Marked {chosen.short_id} as a {kind}: {shown}. "
            "I'll move it when it has finished and a drive has room."
        )

    def _has_post_import_upgrades(self) -> bool:
        active = {"awaiting_import", "awaiting_plex", "needs_video", "trashing"}
        if self.auto_drop_upgrades:
            active.add("pending")
        for state in self.ledger.states().values():
            if state.get("status") not in {"imported", "copied"}:
                continue
            if state.get("upgrade_status") not in active:
                continue
            if candidate_replace_paths(state):
                return True
        return False

    def _run_upgrade_checks(self) -> list[str]:
        notes: list[str] = []
        try:
            # Notes are appended in place so ones for rows already handled (a file
            # moved, a note flagged as sent) survive a later row's Plex/ledger error.
            self._promote_upgrades(notes)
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
        return notes

    def _upgrade_fields(self, info_hash: str, jobs) -> dict:
        state = self.ledger.state(info_hash) or {}
        candidates = candidate_replace_paths(state)
        if not candidates:
            return {}
        roots = self.library_roots or tuple(self.movie_dirs + self.show_dirs)
        if roots and any(not _non_symlink_under_roots(Path(path), roots) for path in candidates):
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

    def _promote_upgrades(self, notes: list[str] | None = None) -> list[str]:
        if notes is None:
            notes = []
        roots = self.library_roots or tuple(self.movie_dirs + self.show_dirs)
        pre_plex = {"awaiting_import", "awaiting_plex", "needs_video"}
        active = set(pre_plex)
        if self.auto_drop_upgrades:
            active.add("pending")
        # A live "trashing" claim belongs to a /drop or an earlier cycle that is
        # still moving files and is left alone. A claim left behind by a crash is
        # reopened (independent of Plex) so /keep, /drop and /upgrades see it again.
        for info_hash, state in self.ledger.states().items():
            if state.get("upgrade_status") == "trashing" and upgrade_claim_is_stale(state):
                self.ledger.mark(
                    info_hash, upgrade_status="awaiting_plex", upgrade_reopened=True,
                )
        states = self.ledger.states()
        awaiting = [
            (info_hash, state)
            for info_hash, state in states.items()
            if state.get("upgrade_status") in active
        ]
        needs_plex = any(
            state.get("upgrade_status") in pre_plex for _digest, state in awaiting
        )
        if needs_plex and (self.plex_db is None or not self.plex_db.exists()):
            note = (
                "Upgrade review is waiting, but the Plex database is missing. "
                "Set library.plex_db so I can confirm the new file before retiring the old copy."
            )
            once = self._once("__upgrade_plex_db__", "needs_plex_db", note)
            if once:
                notes.append(once)
            return notes
        if not awaiting or self.plex_db is None or not self.plex_db.exists():
            return notes
        # Best pending upgrade per old library file in manual-review mode.
        claimed: dict[str, tuple[str, int]] = {}
        if not self.auto_drop_upgrades:
            for digest, state in states.items():
                if state.get("upgrade_status") != "pending":
                    continue
                replace = state.get("replace_path")
                if not replace:
                    continue
                height = int(state.get("new_height") or 0)
                claimed[path_key(replace)] = (digest, height)
        for info_hash, state in awaiting:
            status = state.get("upgrade_status")
            candidates = candidate_replace_paths(state)
            if not candidates:
                continue
            label = self.ledger.label(info_hash)
            candidates = [
                path for path in candidates
                if label is None or self._replace_path_confirms_label(label, path)
            ]
            if not candidates:
                continue
            replace_path = candidates[0]
            old_key = path_key(replace_path)
            label = self.ledger.label(info_hash)
            raw_title = label.title if label else info_hash[:6]
            shown_title = f"{raw_title} ({label.year})" if (label and label.year) else raw_title
            if roots and any(not _non_symlink_under_roots(Path(path), roots) for path in candidates):
                if self._mark_open_upgrade(
                    info_hash, upgrade_status="kept", upgrade_note_sent=True,
                ) and not state.get("upgrade_note_sent"):
                    notes.append(
                        f"Upgrade for {raw_title}: old file is outside library roots, "
                        "so I will not retire it."
                    )
                continue
            live_candidates = [path for path in candidates if os.path.lexists(path)]
            if not live_candidates:
                self._mark_open_upgrade(
                    info_hash,
                    upgrade_status=(
                        "trashed"
                        if state.get("upgrade_reopened") or state.get("trash_paths")
                        else "gone"
                    ),
                )
                continue
            if state.get("status") not in {"imported", "copied"}:
                continue
            new_paths = list(state.get("new_paths") or [])
            # Legacy rows stored only the largest episode; expand once from dest
            # without pulling the old replace_path(s).
            if state.get("dest") and len(new_paths) <= 1:
                old_keys = {path_key(path) for path in candidates}
                recovered = [
                    path for path in _videos_under(Path(state["dest"]))
                    if path_key(path) not in old_keys
                ]
                if recovered and len(recovered) > len(new_paths):
                    new_paths = recovered
                    self.ledger.mark(info_hash, new_paths=new_paths)
            if not new_paths:
                if self._mark_open_upgrade(
                    info_hash,
                    upgrade_status="needs_video",
                    upgrade_note_sent=True,
                ) and not state.get("upgrade_note_sent"):
                    notes.append(
                        f"Upgrade for {raw_title}: imported, but I could not find a "
                        f"main video file to confirm in Plex. "
                        f"Use /keep {info_hash[:6]} if needed."
                    )
                continue
            replace_height = state.get("replace_height")
            old_height_hint = replace_height if isinstance(replace_height, int) else None
            season_pack = bool(
                label is not None
                and label.kind == "show"
                and label.season is not None
                and label.episode is None
            )
            prev_indexed = state.get("upgrade_indexed_count")
            check = confirmed_upgrade_drops(
                self.plex_db,
                new_paths,
                self.min_height,
                replace_path=replace_path,
                replace_paths=candidates,
                replace_height=old_height_hint,
                roots=roots,
                season_pack=season_pack,
                prev_indexed_count=prev_indexed if isinstance(prev_indexed, int) else None,
            )
            if check.status != "ready":
                if (
                    check.indexed_count is not None
                    and check.indexed_count != prev_indexed
                ):
                    self._mark_open_upgrade(
                        info_hash,
                        upgrade_status="awaiting_plex",
                        upgrade_indexed_count=check.indexed_count,
                    )
                    continue
                if status in {"awaiting_import", "needs_video"}:
                    self._mark_open_upgrade(info_hash, upgrade_status="awaiting_plex")
                if status != "pending" and not state.get("upgrade_mismatch_noted"):
                    anchor = live_candidates[0]
                    known = plex_paths_known(self.plex_db, new_paths + [anchor])
                    new_known = any(path_key(path) in known for path in new_paths)
                    old_known = path_key(anchor) in known
                    share = plex_share_item(self.plex_db, anchor, new_paths)
                    if new_known and not old_known:
                        if self._mark_open_upgrade(
                            info_hash,
                            upgrade_status="awaiting_plex",
                            upgrade_mismatch_noted=True,
                        ):
                            notes.append(
                                f"Upgrade for {raw_title} is stuck: the new file is in Plex, "
                                f"but the old library path is not. "
                                f"Check Plex versions, then /keep {info_hash[:6]}."
                            )
                    elif new_known and old_known and not share:
                        if self._mark_open_upgrade(
                            info_hash,
                            upgrade_status="awaiting_plex",
                            upgrade_mismatch_noted=True,
                        ):
                            notes.append(
                                f"Upgrade for {raw_title} is stuck: Plex has both files on "
                                f"different items, so I cannot confirm the upgrade. "
                                f"Merge them in Plex or /keep {info_hash[:6]}."
                            )
                    elif new_known and old_known and share:
                        measured = plex_new_height(
                            self.plex_db, new_paths, replace_path=anchor,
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
                        if self._mark_open_upgrade(
                            info_hash,
                            upgrade_status="awaiting_plex",
                            upgrade_mismatch_noted=True,
                        ):
                            notes.append(
                                f"Upgrade for {raw_title} is stuck: both files are on the same "
                                f"Plex item, but {detail}. "
                                f"Wait for analysis or /keep {info_hash[:6]}."
                            )
                continue

            new_height = check.new_height or self.min_height
            old_height = state.get("replace_height") or "?"
            if not self.auto_drop_upgrades:
                existing = claimed.get(old_key)
                if existing is not None:
                    other_hash, other_height = existing
                    if new_height <= other_height:
                        if self._mark_open_upgrade(
                            info_hash, upgrade_status="gone", upgrade_note_sent=True,
                        ) and not state.get("upgrade_note_sent"):
                            notes.append(
                                f"Upgrade for {raw_title}: kept pending {other_hash[:6]} "
                                f"({other_height}p) over {info_hash[:6]} ({new_height}p) "
                                f"for the same old file."
                            )
                        continue
                # Promote the new candidate first; only then retire the one it beats.
                if not self._mark_open_upgrade(
                    info_hash,
                    upgrade_status="pending",
                    new_height=new_height,
                ):
                    continue
                if existing is not None and self._mark_open_upgrade(
                    existing[0], upgrade_status="gone",
                ):
                    notes.append(
                        f"Upgrade for {raw_title}: replaced pending {existing[0][:6]} "
                        f"({existing[1]}p) with better {info_hash[:6]} ({new_height}p)."
                    )
                claimed[old_key] = (info_hash, new_height)
                notes.append(
                    f"Upgrade ready for review: {info_hash[:6]}  {shown_title} "
                    f"({old_height}p → {new_height}p). /upgrades then /drop or /keep."
                )
                continue

            # Merge against the row as read under the ledger lock at claim time,
            # not the snapshot taken before the Plex checks.
            try:
                claimed_row = self.ledger.claim_upgrade_drop(info_hash, active)
            except OSError:
                # The ledger file could not be written; nothing was moved and the
                # row was restored. Say so accurately instead of blaming Plex.
                log.warning(
                    "importer._promote_upgrades: could not save the ledger before dropping",
                    exc_info=True,
                )
                note = self._once(
                    "__upgrade_ledger_write__",
                    "ledger_write_failed",
                    "Could not save imports.json, so I skipped retiring an old copy "
                    "this cycle. I will retry.",
                )
                if note:
                    notes.append(note)
                continue
            if claimed_row is None:
                continue
            if (self.ledger.state("__upgrade_ledger_write__") or {}).get("status") == "ledger_write_failed":
                self.ledger.mark("__upgrade_ledger_write__", status="ok", note="")
            drops = list(check.drops)
            if label is not None:
                drops = [
                    path for path in drops
                    if self._replace_path_confirms_label(label, str(path))
                ]
            if not drops:
                self.ledger.mark(
                    info_hash,
                    upgrade_status="pending",
                    new_height=new_height,
                )
                continue
            retired = retire_replaced_files(
                drops,
                new_paths,
                self.trash_dir,
                roots,
                title=raw_title,
                year=label.year if label else None,
                # Unattended: never rely on the Recycle Bin (send2trash can delete
                # permanently); require a trash_dir move unless explicitly opted in.
                recycle=False if self.recycle is None else self.recycle,
            )
            if retired.trashed and self.library is not None:
                self.library.forget_files([src for src, _dest in retired.trashed])
            if retired.refresh_dirs and self.plex is not None:
                try:
                    self.plex.refresh_dirs(list(retired.refresh_dirs))
                except Exception:
                    log.warning("importer._promote_upgrades: Plex scan of old dir failed", exc_info=True)
            if retired.failed:
                err_text = public_error(OSError(retired.failed[0][1]))
                if state.get("upgrade_drop_error") != err_text:
                    notes.append(
                        f"Upgrade for {shown_title} ({old_height}p → {new_height}p): "
                        f"could not drop old copy yet ({err_text}). "
                        f"Will retry next cycle, or /keep {info_hash[:6]}."
                    )
                if retired.trashed:
                    notes.append(
                        f"Upgrade for {shown_title}: {len(retired.trashed)} other old "
                        "file(s) were already moved to the trash."
                    )
                    self._clear_sibling_upgrades(
                        info_hash, [str(src) for src, _dest in retired.trashed],
                    )
                self.ledger.mark(
                    info_hash,
                    upgrade_status="pending",
                    new_height=new_height,
                    upgrade_drop_error=err_text,
                    trash_paths=merge_trash_paths(claimed_row, retired.trashed) or None,
                )
                self._flush_quietly()
                continue

            trash_dests = merge_trash_paths(claimed_row, retired.trashed)
            self.ledger.mark(
                info_hash,
                upgrade_status="trashed" if trash_dests else "gone",
                new_height=new_height,
                trash_path=trash_dests[0] if trash_dests else "",
                trash_paths=trash_dests or None,
                upgrade_drop_error=None,
            )
            self._clear_sibling_upgrades(
                info_hash,
                [str(src) for src, _dest in retired.trashed],
            )
            self._flush_quietly()
            if retired.trashed:
                all_recycled = all(
                    dest == RECYCLE_BIN for _src, dest in retired.trashed
                )
                emit(
                    "upgrade.drop",
                    status="ok",
                    torrent_id=info_hash[:8],
                    auto=True,
                    files=len(retired.trashed),
                    old_height=old_height_hint,
                    new_height=new_height,
                    recycle=all_recycled,
                )
                if len(retired.trashed) == 1:
                    src, dest = retired.trashed[0]
                    where = "the Recycle Bin" if dest == RECYCLE_BIN else str(dest)
                    summary = (
                        f"Upgraded {shown_title} ({old_height}p → {new_height}p): "
                        f"moved old copy ({src.name}) to {where}."
                    )
                else:
                    where = (
                        "the Recycle Bin"
                        if all_recycled
                        else str(retired.trashed[0][1].parent)
                    )
                    summary = (
                        f"Upgraded {shown_title} ({old_height}p → {new_height}p): "
                        f"moved {len(retired.trashed)} old episode file(s) to {where}."
                    )
                cleaned = [
                    note for note in retired.settled_notes
                    if note.startswith("Cleaned up:")
                ]
                if cleaned:
                    summary = "\n".join([summary, *cleaned])
                notes.append(summary)
        return notes

    def _flush_quietly(self) -> None:
        """Save the ledger; a locked file is retried later, never allowed to eat notes."""
        try:
            self.ledger.flush()
        except OSError:
            log.warning("importer: could not save the ledger; will retry", exc_info=True)

    def _mark_open_upgrade(self, info_hash: str, **fields) -> bool:
        """Write an upgrade status only if the row is still open (not kept/dropped)."""
        return self.ledger.mark_upgrade_if_open(
            info_hash,
            {"awaiting_import", "awaiting_plex", "needs_video", "pending"},
            **fields,
        )

    def _clear_sibling_upgrades(
        self, winner: str, retired_paths: list[str],
    ) -> None:
        retired_keys = {path_key(path) for path in retired_paths if path}
        if not retired_keys:
            return
        for digest, state in self.ledger.states().items():
            if digest == winner:
                continue
            if state.get("upgrade_status") not in {
                "pending", "awaiting_import", "awaiting_plex", "needs_video",
            }:
                continue
            other_paths = candidate_replace_paths(state)
            if other_paths and all(path_key(path) in retired_keys for path in other_paths):
                self.ledger.mark(digest, upgrade_status="gone")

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

    def _arrival_paths(self, state: dict, roots) -> list[str]:
        """Paths to check in Plex: copy-time files, or the same names after a shelf move."""
        recorded: list[str] = []
        missing_names: set[str] = set()
        for raw in state.get("insight_paths") or []:
            path = Path(str(raw))
            if path.is_symlink() or not under_roots(path, roots):
                continue
            recorded.append(str(path))
            if not path.exists():
                missing_names.add(path.name.casefold())
        if not missing_names:
            return recorded
        found = [path for path in recorded if Path(path).exists()]
        relocated: dict[str, list[str]] = {name: [] for name in missing_names}
        for root in roots:
            folder = Path(root)
            if folder.is_symlink() or not under_roots(folder, roots):
                continue
            for raw_video in _videos_under(folder, roots, limit=100_000):
                video = Path(raw_video)
                name = video.name.casefold()
                if name not in relocated:
                    continue
                if video.is_symlink() or not under_roots(video, roots):
                    continue
                relocated[name].append(str(video))
        seen = {path_key(path) for path in found}
        for name in missing_names:
            matches = []
            for path in relocated.get(name) or []:
                key = path_key(path)
                if key in seen or key in {path_key(item) for item in matches}:
                    continue
                matches.append(path)
            # A rename or a second copy with the same name is ambiguous.
            if len(matches) != 1:
                return []
            seen.add(path_key(matches[0]))
            found.append(matches[0])
        if len(found) != len(recorded):
            return []
        return found

    def _note_plex_arrivals(self) -> None:
        """Stamp a request once every file this import wrote is in the Plex DB.

        Copy-time paths count first. If a later shelf move relocated the same
        filename under the recorded dest, that new path counts too. An older
        episode already sitting in the same season folder must not look like
        this request arrived.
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
            videos = self._arrival_paths(state, roots)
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
        torrents = []
        deluge_ok = True
        try:
            torrents = self.deluge.list_torrents()
        except Exception as exc:
            log.warning("backlog gauge skipped Deluge list: %s", public_error(exc))
            deluge_ok = False
        live = {str(getattr(item, "hash", "") or "").lower() for item in torrents}
        downloading = 0
        awaiting_plex = 0
        for digest, state in self.ledger.states().items():
            if not state.get("requested_at") or state.get("plex_seen_at"):
                continue
            if state.get("status") == "failed":
                continue
            if state.get("copied_at"):
                awaiting_plex += 1
                continue
            if deluge_ok and digest.lower() in live:
                downloading += 1
        if deluge_ok:
            record_backlog(downloading=downloading, awaiting_plex=awaiting_plex)
        else:
            record_awaiting_plex(awaiting_plex)
            return
        totals = {"active": 0, "queued": 0, "done": 0}
        active_titles: list[str] = []
        queued_titles: list[str] = []
        done_titles: list[str] = []
        for item in torrents:
            kind = _torrent_bucket(item)
            totals[kind] = totals.get(kind, 0) + 1
            title = _torrent_title(item)
            if not title:
                continue
            if kind == "active" and len(active_titles) < 20:
                active_titles.append(title)
            elif kind == "queued" and len(queued_titles) < 20:
                queued_titles.append(title)
            elif kind == "done" and len(done_titles) < 20:
                done_titles.append(title)
        record_deluge(active=totals["active"], queued=totals["queued"], done=totals["done"])
        emit(
            "queue.snapshot",
            status="ok",
            active=totals["active"],
            queued=totals["queued"],
            done=totals["done"],
            downloading=downloading,
            awaiting_plex=awaiting_plex,
            active_titles=active_titles or None,
            queued_titles=queued_titles or None,
            done_titles=done_titles or None,
        )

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


def _torrent_bucket(item) -> str:
    progress = float(getattr(item, "progress", 0) or 0)
    state = str(getattr(item, "state", "") or "")
    if not state and progress <= 0:
        return "queued"
    return bucket(type("BucketView", (), {"progress": progress, "state": state})())


def _torrent_title(item) -> str:
    name = _one_line(redact_paths(str(getattr(item, "name", "") or "")), limit=120)
    if not name:
        return ""
    progress = getattr(item, "progress", None)
    short = str(getattr(item, "hash", "") or "")[:6]
    bits = [part for part in (short, f"{float(progress):.0f}%" if progress is not None else "", name) if part]
    return " ".join(bits)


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


def _non_symlink_under_roots(path: Path, roots) -> bool:
    try:
        if stat.S_ISLNK(path.lstat().st_mode):
            return under_roots(path.parent, roots)
    except OSError:
        pass
    return under_roots(path, roots)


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
