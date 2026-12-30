from __future__ import annotations

import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from plex_queue.errors import redact_paths
from plex_queue.place import Label
from plex_queue.signed_state import read_signed_json, write_signed_json


def _title_key_for_label(label: Label) -> str | None:
    from plex_queue.boost import title_group_key_from_label

    return title_group_key_from_label(label)

log = logging.getLogger(__name__)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def elapsed_ms(stamp: object) -> int | None:
    """Milliseconds from an ISO timestamp until now, or None when it is unusable."""
    if not stamp:
        return None
    try:
        then = datetime.fromisoformat(str(stamp))
    except ValueError:
        log.debug("ledger.elapsed_ms: handled ValueError", exc_info=True)
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - then.astimezone(timezone.utc)
    return max(0, int(delta.total_seconds() * 1000))


def _display_name(value: object) -> str:
    clean = " ".join(redact_paths(str(value or "")).split())
    if len(clean) > 80:
        return clean[:79] + "…"
    return clean


def _stamp_from_dest(dest: object) -> str | None:
    if not dest:
        return None
    try:
        mtime = Path(str(dest)).stat().st_mtime
    except OSError:
        log.warning("ledger._stamp_from_dest: handled OSError", exc_info=True)
        return None
    return datetime.fromtimestamp(mtime, tz=timezone.utc).replace(microsecond=0).isoformat()


# The importer and the bot share one process, so a ``trashing`` claim made by this
# process is live however long the moves take. Only a claim from an earlier run
# (a crash) can be stale. A per-process token avoids any dependence on the clock.
_PROCESS_TOKEN = uuid.uuid4().hex


def upgrade_claim_is_stale(state: dict) -> bool:
    """True when a ``trashing`` claim was left behind by a previous process."""
    return state.get("upgrade_claim_owner") != _PROCESS_TOKEN


class Ledger:
    def __init__(self, path: Path, secret: str = ""):
        self.path = path
        self._secret = str(secret or "")
        self._lock = threading.Lock()
        self._data: dict | None = None
        self._dirty = False

    def remember(
        self,
        info_hash: str,
        label: Label,
        *,
        replace_path: str | None = None,
        replace_paths: list[str] | tuple[str, ...] | None = None,
        replace_height: int | None = None,
        requested_by: int | None = None,
        requester_name: str | None = None,
        requested_at: str | None = None,
    ) -> None:
        """Remember a label for a torrent.

        ``requested_by`` is the Telegram id of whoever added it. Pass it only when
        this call actually added the torrent: passing it sets (and replaces) the
        requester, and omitting it keeps whoever is already recorded.
        The first such call also stamps ``requested_at`` and, when given, the
        display name. Later calls do not move that clock.
        """
        with self._lock:
            data = self._ensure()
            digest = info_hash.lower()
            data.setdefault("labels", {})[digest] = {
                "kind": label.kind,
                "title": label.title,
                "year": label.year,
                "season": label.season,
                "episode": label.episode,
            }
            states = data.setdefault("states", {})
            current = dict(states.get(digest) or {})
            title_key = _title_key_for_label(label)
            if title_key:
                current["title_key"] = title_key
            else:
                # Kind/season change (e.g. movie → multi-season show) must not
                # keep a stale movie|… or show|…sNN key.
                current.pop("title_key", None)
            if requested_by:
                current["requested_by"] = int(requested_by)
                stamp = str(requested_at or "").strip()
                if not stamp or len(stamp) > 40:
                    stamp = utc_now_iso()
                current.setdefault("requested_at", stamp)
            shown = _display_name(requester_name)
            if shown:
                current.setdefault("requester_name", shown)
            if replace_path:
                current["replace_path"] = replace_path
                current["replace_height"] = replace_height
                if replace_paths:
                    current["replace_paths"] = [str(item) for item in replace_paths if item]
                current.setdefault("upgrade_status", "awaiting_import")
            states[digest] = current
            self._dirty = True
            self._flush_unlocked()

    def label(self, info_hash: str) -> Label | None:
        with self._lock:
            raw = self._ensure().get("labels", {}).get(info_hash.lower())
        if not raw:
            return None
        return Label(
            kind=raw["kind"],
            title=raw["title"],
            year=raw.get("year"),
            season=raw.get("season"),
            episode=raw.get("episode"),
        )

    def state(self, info_hash: str) -> dict | None:
        with self._lock:
            found = self._ensure().get("states", {}).get(info_hash.lower())
        return dict(found) if found else None

    def states(self) -> dict[str, dict]:
        with self._lock:
            return {key: dict(value) for key, value in self._ensure().get("states", {}).items()}

    def mark(self, info_hash: str, **fields) -> None:
        # Who added a torrent is written only by remember() when it is really
        # added; later status updates must never rewrite it.
        fields.pop("requested_by", None)
        fields.pop("requested_at", None)
        fields.pop("requester_name", None)
        with self._lock:
            data = self._ensure()
            states = data.setdefault("states", {})
            current = dict(states.get(info_hash.lower()) or {})
            status = fields.get("status")
            if status in {"imported", "copied"} and "imported_at" not in fields:
                # Stamp the first successful transfer; keep it on later mark()s.
                # Prefer dest mtime when backfilling pre-stamp ledger rows.
                fields = dict(fields)
                fields["imported_at"] = (
                    current.get("imported_at")
                    or _stamp_from_dest(fields.get("dest") or current.get("dest"))
                    or utc_now_iso()
                )
            current.update(fields)
            states[info_hash.lower()] = current
            self._dirty = True

    def claim_upgrade_drop(self, info_hash: str, allowed: set[str]) -> dict | None:
        """Atomically mark upgrade_status='trashing' if still in ``allowed``.

        Prevents a concurrent ``/keep`` or ``/drop`` from racing an automatic
        upgrade drop. A live ``trashing`` claim is never taken twice; only a
        stale one (left by a crash) can be reclaimed.
        """
        with self._lock:
            data = self._ensure()
            states = data.setdefault("states", {})
            key = info_hash.lower()
            current = dict(states.get(key) or {})
            status = current.get("upgrade_status")
            if status not in allowed:
                return None
            if status == "trashing" and not upgrade_claim_is_stale(current):
                return None
            previous = dict(current)
            current["upgrade_status"] = "trashing"
            current["upgrade_claimed_at"] = time.time()
            current["upgrade_claim_owner"] = _PROCESS_TOKEN
            states[key] = current
            self._dirty = True
            try:
                self._flush_unlocked()
            except OSError:
                # Nothing moved yet: do not leave a live-looking claim behind.
                states[key] = previous
                raise
            return dict(current)

    def mark_upgrade_if_open(
        self, info_hash: str, allowed: set[str], **fields,
    ) -> bool:
        """Update an upgrade row only while its upgrade_status is still in ``allowed``.

        Keeps a slow importer pass from overwriting a concurrent ``/keep`` or
        ``/drop`` with a stale status.
        """
        with self._lock:
            data = self._ensure()
            states = data.setdefault("states", {})
            key = info_hash.lower()
            current = dict(states.get(key) or {})
            if current.get("upgrade_status") not in allowed:
                return False
            current.update(fields)
            states[key] = current
            self._dirty = True
            return True

    def keep_upgrade_if_open(self, info_hash: str, allowed: set[str]) -> bool:
        """Atomically mark upgrade_status='kept' only while still in ``allowed``."""
        with self._lock:
            data = self._ensure()
            states = data.setdefault("states", {})
            key = info_hash.lower()
            current = dict(states.get(key) or {})
            if current.get("upgrade_status") not in allowed:
                return False
            current["upgrade_status"] = "kept"
            states[key] = current
            self._dirty = True
            self._flush_unlocked()
            return True

    def link_boost_group(self, original: str, alternate: str) -> str:
        """Link two digests so a finished import can clear the incomplete sibling."""
        return self.link_boost_members(original, [alternate])

    def link_boost_members(self, primary: str, others: list[str]) -> str:
        """Put primary + others on one boost_group (same-title stuck set)."""
        with self._lock:
            data = self._ensure()
            states = data.setdefault("states", {})
            orig = primary.lower()
            current = dict(states.get(orig) or {})
            group = str(current.get("boost_group") or orig).lower()
            current["boost_group"] = group
            states[orig] = current
            for item in others:
                digest = str(item).lower()
                if not digest or digest == orig:
                    continue
                row = dict(states.get(digest) or {})
                row["boost_group"] = group
                row.setdefault("boost_of", orig)
                states[digest] = row
            self._dirty = True
            self._flush_unlocked()
            return group

    def boost_group_members(self, info_hash: str) -> list[str]:
        """Return every digest sharing this torrent's boost_group (including itself)."""
        digest = info_hash.lower()
        state = self.state(digest) or {}
        group = str(state.get("boost_group") or "").lower()
        if not group:
            return [digest]
        members = [
            key for key, row in self.states().items()
            if str(row.get("boost_group") or "").lower() == group
        ]
        if digest not in members:
            members.append(digest)
        return sorted(members)

    def clear_boost_links(self, info_hash: str) -> None:
        with self._lock:
            data = self._ensure()
            states = data.setdefault("states", {})
            digest = info_hash.lower()
            current = dict(states.get(digest) or {})
            current.pop("boost_group", None)
            current.pop("boost_of", None)
            current["boost_cleared"] = True
            states[digest] = current
            self._dirty = True

    def _orphan_path(self) -> Path:
        return self.path.with_name("orphan-adds.json")

    def note_orphan(self, info_hash: str, user_id: int) -> None:
        """Remember who added a torrent when the main ledger write failed.

        Kept in a separate file so a failed ``imports.json`` write can still
        count toward that person's active cap after a restart.
        """
        with self._lock:
            path = self._orphan_path()
            data = read_signed_json(path, self._secret, label="orphan adds")
            adds = {
                str(key).lower(): int(value)
                for key, value in dict(data.get("adds") or {}).items()
            }
            adds[info_hash.lower()] = int(user_id)
            write_signed_json(path, {"adds": adds}, self._secret)

    def clear_orphan(self, info_hash: str) -> None:
        with self._lock:
            path = self._orphan_path()
            if not path.exists():
                return
            data = read_signed_json(path, self._secret, label="orphan adds")
            adds = {
                str(key).lower(): int(value)
                for key, value in dict(data.get("adds") or {}).items()
            }
            if info_hash.lower() not in adds:
                return
            adds.pop(info_hash.lower(), None)
            write_signed_json(path, {"adds": adds}, self._secret)

    def orphans_for(self, user_id: int) -> set[str]:
        with self._lock:
            path = self._orphan_path()
            if not path.exists():
                return set()
            data = read_signed_json(path, self._secret, label="orphan adds")
            return {
                str(key).lower()
                for key, value in dict(data.get("adds") or {}).items()
                if int(value) == int(user_id)
            }

    def flush(self) -> None:
        with self._lock:
            self._flush_unlocked()

    def _ensure(self) -> dict:
        if self._data is None:
            self._data = self._read()
            self._dirty = False
        return self._data

    def _read(self) -> dict:
        return read_signed_json(self.path, self._secret, label="import ledger")

    def _flush_unlocked(self) -> None:
        if self._data is None or not self._dirty:
            return
        write_signed_json(self.path, self._data, self._secret)
        self._dirty = False
