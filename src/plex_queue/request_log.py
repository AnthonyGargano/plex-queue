"""Capped JSONL log of Telegram/CLI request outcomes for owner review."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path

from plex_queue.errors import redact_paths
from plex_queue.securefs import protect_file

log = logging.getLogger(__name__)

MAX_LINES = 800
QUERY_LIMIT = 200
FAIL_OUTCOMES = frozenset({
    "nothing", "clarify", "lookup_failed", "other", "error", "limited",
})


class RequestOutcomeLog:
    """Append-only ring of recent request outcomes under data/."""

    def __init__(self, path: Path, *, max_lines: int = MAX_LINES):
        self.path = Path(path)
        self.max_lines = max(1, int(max_lines))
        self._lock = threading.Lock()

    def record(
        self,
        *,
        outcome: str,
        query: str,
        title: str | None = None,
        kind: str | None = None,
        season: int | None = None,
        episode: int | None = None,
        tokens: tuple[str, ...] | list[str] | None = None,
        user_id: int | None = None,
        queued: int = 0,
    ) -> None:
        row = {
            "ts": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "outcome": str(outcome or "other"),
            "query": _clip(redact_paths(query or ""), QUERY_LIMIT),
            "title": _clip(redact_paths(title or ""), 120) or None,
            "kind": kind or None,
            "season": season,
            "episode": episode,
            "tokens": list(tokens or [])[:20] or None,
            "user_id": int(user_id) if user_id else None,
            "queued": int(queued or 0),
        }
        # Drop nulls for a tighter line.
        payload = {key: value for key, value in row.items() if value is not None}
        line = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                existing = []
                if self.path.is_file():
                    existing = self.path.read_text(encoding="utf-8").splitlines()
                existing.append(line)
                if len(existing) > self.max_lines:
                    existing = existing[-self.max_lines :]
                temporary = self.path.with_suffix(self.path.suffix + ".tmp")
                temporary.write_text("\n".join(existing) + "\n", encoding="utf-8")
                protect_file(temporary)
                temporary.replace(self.path)
                protect_file(self.path)
            except OSError:
                log.warning("could not append request outcome log", exc_info=True)

    def recent(
        self,
        *,
        limit: int = 30,
        failures_only: bool = False,
    ) -> list[dict]:
        limit = max(1, min(100, int(limit)))
        with self._lock:
            if not self.path.is_file():
                return []
            try:
                lines = self.path.read_text(encoding="utf-8").splitlines()
            except OSError:
                log.warning("could not read request outcome log", exc_info=True)
                return []
        rows: list[dict] = []
        for raw in reversed(lines):
            text = raw.strip()
            if not text:
                continue
            try:
                row = json.loads(text)
            except json.JSONDecodeError:
                log.debug("request_log.RequestOutcomeLog.recent: handled json.JSONDecodeError", exc_info=True)
                continue
            if not isinstance(row, dict):
                continue
            if failures_only and str(row.get("outcome") or "") not in FAIL_OUTCOMES:
                continue
            rows.append(row)
            if len(rows) >= limit:
                break
        return rows

    def format_recent(self, *, limit: int = 30, failures_only: bool = False) -> str:
        rows = self.recent(limit=limit, failures_only=failures_only)
        if not rows:
            label = "failed requests" if failures_only else "requests"
            return f"No {label} logged yet."
        header = "Recent failed requests:" if failures_only else "Recent requests:"
        lines = [header]
        for row in rows:
            stamp = str(row.get("ts") or "")[-8:]  # HH:MM:SS from ISO when possible
            if "T" in str(row.get("ts") or ""):
                stamp = str(row["ts"]).split("T", 1)[1][:8]
            outcome = str(row.get("outcome") or "?")
            query = str(row.get("query") or row.get("title") or "")
            kind = str(row.get("kind") or "")
            season = row.get("season")
            bits = [stamp, outcome]
            if kind:
                bits.append(kind)
            if season is not None:
                bits.append(f"S{int(season):02d}")
            bits.append(query)
            lines.append("  ".join(bits))
        return "\n".join(lines)


def _clip(text: str, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) > limit:
        return clean[: limit - 1] + "…"
    return clean
