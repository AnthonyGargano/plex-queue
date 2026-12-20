from __future__ import annotations

import logging
from dataclasses import dataclass

import pytest

from plex_queue import logsetup
from plex_queue.logsetup import (
    RedactingFormatter,
    redact_text,
    secret_values,
    setup_file_logging,
)
from plex_queue.plexdb import read_plex


@pytest.fixture
def clean_root_logger():
    root = logging.getLogger()
    handlers = list(root.handlers)
    level = root.level
    plex_level = logging.getLogger("plex_queue").level
    yield root
    for handler in list(root.handlers):
        if handler not in handlers:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(level)
    logging.getLogger("plex_queue").setLevel(plex_level)


def test_redact_text_scrubs_telegram_token_and_query_secrets():
    token = "1234567890:ABCdefGHIjklMNOpqrSTUvwxYZ_0123456789"
    text = (
        f"POST https://api.telegram.org/bot{token}/getUpdates "
        "GET http://127.0.0.1:32400/x?X-Plex-Token=abc123def&type=1 "
        "GET /api?apikey=topsecretkey&q=1"
    )
    cleaned = redact_text(text)
    assert token not in cleaned
    assert "abc123def" not in cleaned
    assert "topsecretkey" not in cleaned
    assert "type=1" in cleaned
    assert "bot[redacted]/getUpdates" in cleaned


def test_redact_text_scrubs_authorization_header_and_exact_secrets():
    cleaned = redact_text(
        "headers {'Authorization': 'Bearer abcdef123456'} pw=hunter2hunter2",
        secrets=("hunter2hunter2",),
    )
    assert "abcdef123456" not in cleaned
    assert "hunter2hunter2" not in cleaned


def test_formatter_redacts_traceback_text():
    secret = "super-private-value"
    try:
        raise OSError(f"failed using {secret}")
    except OSError:
        record = logging.LogRecord(
            "plex_queue.test", logging.WARNING, __file__, 1, "boom", None,
            exc_info=__import__("sys").exc_info(),
        )
    text = RedactingFormatter(secrets=(secret,)).format(record)
    assert secret not in text
    assert "OSError" in text
    assert "Traceback" in text


def test_secret_values_reads_nested_dataclasses_and_skips_benign_fields():
    @dataclass(frozen=True)
    class Inner:
        api_key: str
        languages: str

    @dataclass(frozen=True)
    class Outer:
        token: str
        owner_id: int
        deluge_password: str
        nested: Inner
        name: str

    outer = Outer("tok-123456", 7, "pw-123456", Inner("key-123456", "en"), "plain")
    found = secret_values(outer)
    assert set(found) == {"tok-123456", "pw-123456", "key-123456"}


def test_setup_file_logging_keeps_debug_tracebacks_and_redacts(
    tmp_path, clean_root_logger,
):
    secret = "setup-secret-value-1234"
    path = setup_file_logging(tmp_path, [secret])
    assert path == tmp_path / "plex-queue.log"
    log = logging.getLogger("plex_queue.sample")
    try:
        raise TimeoutError(f"timed out with {secret}")
    except TimeoutError:
        log.debug("quiet handled error", exc_info=True)
        log.warning(
            "call https://api.telegram.org/bot%s/getMe failed",
            "999999999:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        )
    for handler in logging.getLogger().handlers:
        handler.flush()
    text = path.read_text(encoding="utf-8")
    assert "quiet handled error" in text
    assert "TimeoutError" in text
    assert secret not in text
    assert "999999999:AAAA" not in text


def test_setup_file_logging_is_idempotent(tmp_path, clean_root_logger):
    before = len(logging.getLogger().handlers)
    setup_file_logging(tmp_path)
    after_first = len(logging.getLogger().handlers)
    setup_file_logging(tmp_path)
    assert len(logging.getLogger().handlers) == after_first
    assert after_first == before + 1


def test_setup_file_logging_survives_unwritable_dir(tmp_path, clean_root_logger):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file in the way", encoding="utf-8")
    assert setup_file_logging(blocker) is None


def test_console_is_scrubbed_even_when_file_cannot_open(tmp_path, clean_root_logger):
    secret = "console-secret-value"
    console = logging.StreamHandler()
    clean_root_logger.addHandler(console)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file in the way", encoding="utf-8")
    assert setup_file_logging(blocker, [secret]) is None
    record = logging.LogRecord(
        "plex_queue.t", logging.INFO, __file__, 1, "x %s", (secret,), None,
    )
    assert secret not in console.format(record)
    assert logging.getLogger("httpx").level == logging.WARNING


def test_throttle_limits_repeated_debug_but_not_warnings():
    flt = logsetup.ThrottleFilter(burst=3, window=60)

    def rec(level, msg="per-file failure"):
        return logging.LogRecord("plex_queue.t", level, __file__, 1, msg, None, None)

    passed = sum(flt.filter(rec(logging.DEBUG)) for _ in range(20))
    assert passed == 3
    assert flt.filter(rec(logging.DEBUG, "different message"))
    assert all(flt.filter(rec(logging.WARNING)) for _ in range(20))
    assert all(flt.filter(rec(logging.INFO, "%s")) for _ in range(20))


def test_throttle_window_resets(monkeypatch):
    clock = {"now": 100.0}
    monkeypatch.setattr(logsetup.time, "monotonic", lambda: clock["now"])
    flt = logsetup.ThrottleFilter(burst=1, window=10)
    record = logging.LogRecord("plex_queue.t", logging.DEBUG, __file__, 1, "m", None, None)
    assert flt.filter(record)
    assert not flt.filter(record)
    clock["now"] += 11
    assert flt.filter(record)


def test_read_plex_logs_underlying_sqlite_error(tmp_path, caplog):
    bad = tmp_path / "not-a-db.db"
    bad.write_bytes(b"this is not a sqlite database at all")
    with caplog.at_level(logging.WARNING, logger="plex_queue.plexdb"):
        with pytest.raises(OSError):
            read_plex(
                bad, lambda connection: connection.execute("SELECT 1").fetchone(),
            )
    assert any("plex db read failed" in record.getMessage() for record in caplog.records)


def test_install_excepthooks_logs_uncaught(clean_root_logger, caplog, monkeypatch):
    import sys
    import threading

    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    logsetup.install_excepthooks()
    with caplog.at_level(logging.CRITICAL, logger="plex_queue"):
        try:
            raise RuntimeError("worker died")
        except RuntimeError:
            sys.excepthook(*sys.exc_info())
    assert any("uncaught exception" in record.getMessage() for record in caplog.records)
