"""Read-only access to the live Plex SQLite library database.

Plex keeps the library in WAL mode and writes while scanning. Opening with
``immutable=1`` ignores the WAL and can report ``database disk image is
malformed`` even when the file is fine. This helper uses a normal read-only
connection, waits on locks, and retries short live-write failures.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar
from urllib.parse import quote

T = TypeVar("T")

log = logging.getLogger(__name__)

_BUSY_MS = 2000
_ATTEMPTS = 3
_DELAYS = (0.2, 0.5)


def read_plex(path: Path, reader: Callable[[sqlite3.Connection], T]) -> T:
    """Open ``path`` read-only and run ``reader``, retrying live-write errors."""
    last: sqlite3.Error | None = None
    for attempt in range(_ATTEMPTS):
        connection = None
        try:
            connection = _connect(path)
            return reader(connection)
        except sqlite3.Error as exc:
            last = exc
            if attempt + 1 >= _ATTEMPTS or not _transient(exc):
                break
            log.debug(
                "plex db read attempt %d/%d failed (%s); retrying",
                attempt + 1, _ATTEMPTS, exc,
            )
            time.sleep(_DELAYS[min(attempt, len(_DELAYS) - 1)])
        finally:
            if connection is not None:
                connection.close()
    # The user-facing OSError is deliberately generic; keep the real sqlite error.
    log.warning("plex db read failed: %s", last, exc_info=last)
    raise _as_oserror(last) from last


def _connect(path: Path) -> sqlite3.Connection:
    uri = quote(Path(path).resolve().as_posix(), safe="/:")
    connection = sqlite3.connect(
        f"file:{uri}?mode=ro",
        uri=True,
        timeout=_BUSY_MS / 1000,
    )
    try:
        connection.execute(f"PRAGMA busy_timeout={_BUSY_MS}")
        connection.execute("PRAGMA query_only=ON")
        # SQLite can open a non-database file and execute a constant expression
        # without reading it. Force a lightweight schema read before the caller
        # runs, so invalid files fail consistently without a full integrity scan.
        connection.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
    except BaseException:
        connection.close()
        raise
    return connection


def _transient(exc: sqlite3.Error) -> bool:
    text = str(exc).lower()
    if "not a database" in text:
        return False
    # busy_timeout already waited on locks; retrying would stack that wait.
    if "locked" in text or "busy" in text:
        return False
    return any(
        bit in text
        for bit in (
            "malformed",
            "disk image",
            "unable to open",
            "disk i/o",
            "i/o error",
        )
    )


def _as_oserror(exc: sqlite3.Error | None) -> OSError:
    if exc is None:
        return OSError("Plex database could not be opened.")
    text = str(exc).lower()
    if "unable to open" in text:
        return OSError(f"Plex database could not be opened: {exc}")
    return OSError(
        "Plex database is busy or unreadable (locked, mid-write, or damaged). "
        "Will retry; close Plex only if this keeps happening."
    )
