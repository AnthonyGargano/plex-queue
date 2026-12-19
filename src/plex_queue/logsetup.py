"""Process logging: console plus a rotating, redacted file under ``data/``.

The scheduled task runs windowless (``pythonw``), so anything only printed to
the console is lost. The file keeps every handled error (with tracebacks) so a
transient failure can be diagnosed after the fact.
"""

from __future__ import annotations

import dataclasses
import logging
import re
import threading
import time
from collections.abc import Iterable
from logging.handlers import RotatingFileHandler
from pathlib import Path

from plex_queue.sensitive import is_sensitive_key

LOG_NAME = "plex-queue.log"
_MAX_BYTES = 2_000_000
_BACKUPS = 3
_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_MIN_SECRET_LEN = 6

# Telegram puts the bot token in the URL path (``/bot<id>:<secret>/getMe``).
_TELEGRAM_TOKEN = re.compile(r"(?i)\bbot\d{6,}:[A-Za-z0-9_-]{20,}")
_BARE_TELEGRAM = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b")
_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:x-plex-token|token|api[_-]?key|apikey|password|secret)=)[^&\s'\"]+"
)
_HEADER_SECRET = re.compile(
    r"(?i)((?:x-plex-token|authorization|api-key|cookie)['\"]?\s*[:=]\s*['\"]?)"
    r"(?:bearer\s+)?[^\s'\",}&]+"
)


class RedactingFormatter(logging.Formatter):
    """Format records, then scrub tokens and configured secret values."""

    def __init__(self, fmt: str = _FORMAT, secrets: Iterable[str] = ()):
        super().__init__(fmt)
        self._secrets = tuple(
            sorted(
                {str(item) for item in secrets if len(str(item)) >= _MIN_SECRET_LEN},
                key=len,
                reverse=True,
            )
        )

    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record), self._secrets)


def redact_text(text: str, secrets: Iterable[str] = ()) -> str:
    value = str(text)
    for secret in secrets:
        if secret and secret in value:
            value = value.replace(secret, "[redacted]")
    value = _TELEGRAM_TOKEN.sub("bot[redacted]", value)
    value = _BARE_TELEGRAM.sub("[redacted]", value)
    value = _QUERY_SECRET.sub(r"\1[redacted]", value)
    return _HEADER_SECRET.sub(r"\1[redacted]", value)


def secret_values(config: object) -> list[str]:
    """Exact secret strings held by ``config`` (including nested dataclasses)."""
    found: list[str] = []
    _collect(config, found, depth=0)
    return found


def _collect(node: object, found: list[str], depth: int) -> None:
    if depth > 3 or not dataclasses.is_dataclass(node) or isinstance(node, type):
        return
    for field in dataclasses.fields(node):
        value = getattr(node, field.name, None)
        if dataclasses.is_dataclass(value):
            _collect(value, found, depth + 1)
        elif isinstance(value, str) and value and is_sensitive_key(field.name):
            found.append(value)


def install_excepthooks() -> None:
    """Log uncaught exceptions (main and worker threads); pythonw has no console."""
    import sys
    import threading

    previous = sys.excepthook
    previous_thread = threading.excepthook

    def _main_hook(exc_type, exc, tb) -> None:
        if not issubclass(exc_type, KeyboardInterrupt):
            logging.getLogger("plex_queue").critical(
                "uncaught exception", exc_info=(exc_type, exc, tb),
            )
        previous(exc_type, exc, tb)

    def _thread_hook(args) -> None:
        if args.exc_type is not SystemExit:
            logging.getLogger("plex_queue").critical(
                "uncaught exception in thread %s",
                getattr(args.thread, "name", "?"),
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
            )
        previous_thread(args)

    sys.excepthook = _main_hook
    threading.excepthook = _thread_hook


class ThrottleFilter(logging.Filter):
    """Rate-limit repeated DEBUG records so per-file failures cannot flood.

    Keyed by logger and message template; INFO and above (including the
    ``plex_queue.events`` audit trail) always pass.
    """

    def __init__(self, burst: int = 5, window: float = 60.0, max_keys: int = 512):
        super().__init__()
        self._burst = burst
        self._window = window
        self._max_keys = max_keys
        self._seen: dict[tuple[str, str], tuple[float, int]] = {}
        self._lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.INFO:
            return True  # INFO carries the audit events; never drop those
        key = (record.name, str(record.msg))
        now = time.monotonic()
        with self._lock:
            started, count = self._seen.get(key, (now, 0))
            if now - started >= self._window:
                started, count = now, 0
            if count >= self._burst:
                return False
            if len(self._seen) >= self._max_keys and key not in self._seen:
                self._seen.clear()
            self._seen[key] = (started, count + 1)
        return True


def harden_console_logging(secrets: Iterable[str] = ()) -> None:
    """Scrub secrets on existing handlers and quiet loggers that print URLs."""
    secrets = tuple(secrets)
    for existing in logging.getLogger().handlers:
        if not isinstance(existing, RotatingFileHandler):
            existing.setLevel(logging.INFO)
            existing.setFormatter(RedactingFormatter(_FORMAT, secrets))
    # httpx logs full request URLs (including the Telegram bot token) at INFO.
    for noisy in ("httpx", "httpcore", "telegram", "apscheduler", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def setup_file_logging(
    data_dir: Path,
    secrets: Iterable[str] = (),
    *,
    level: int = logging.DEBUG,
) -> Path | None:
    """Attach a rotating redacted file handler to the root logger.

    ``plex_queue`` loggers go to DEBUG so swallowed-error tracebacks are kept in
    the file while the console stays at INFO. Repeated DEBUG records are
    throttled. Returns the log path, or None when the file cannot be opened
    (the bot must still start; console scrubbing still applies).
    """
    from plex_queue.securefs import protect_file

    path = Path(data_dir) / LOG_NAME
    secrets = tuple(secrets)
    harden_console_logging(secrets)
    root = logging.getLogger()
    for handler in root.handlers:
        if isinstance(handler, RotatingFileHandler) and Path(
            handler.baseFilename
        ) == path.resolve():
            return path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            path, maxBytes=_MAX_BYTES, backupCount=_BACKUPS, encoding="utf-8",
        )
    except OSError:
        logging.getLogger(__name__).warning(
            "could not open %s for logging", path, exc_info=True,
        )
        return None
    handler.setLevel(level)
    handler.setFormatter(RedactingFormatter(_FORMAT, secrets))
    handler.addFilter(ThrottleFilter())
    root.addHandler(handler)
    logging.getLogger("plex_queue").setLevel(logging.DEBUG)
    protect_file(path)
    return path
