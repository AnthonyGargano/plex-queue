from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from plex_queue import plexdb
from plex_queue.plexdb import read_plex
from plex_queue.upgrades import plex_parts_by_item


def _wal_db(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            "CREATE TABLE media_parts (id INTEGER PRIMARY KEY, file TEXT)"
        )
        connection.execute("INSERT INTO media_parts(file) VALUES ('a.mkv')")
        connection.commit()
    finally:
        connection.close()


def test_read_plex_sees_wal_commits(tmp_path):
    db = tmp_path / "plex.db"
    _wal_db(db)
    writer = sqlite3.connect(db)
    try:
        writer.execute("INSERT INTO media_parts(file) VALUES ('b.mkv')")
        writer.commit()
        count = read_plex(
            db,
            lambda connection: connection.execute(
                "SELECT COUNT(*) FROM media_parts"
            ).fetchone()[0],
        )
    finally:
        writer.close()
    assert count == 2


def test_read_plex_retries_transient_malformed(tmp_path, monkeypatch):
    db = tmp_path / "plex.db"
    _wal_db(db)
    calls = {"n": 0}
    real = plexdb._connect

    def flaky(path):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.DatabaseError("database disk image is malformed")
        return real(path)

    monkeypatch.setattr(plexdb, "_connect", flaky)
    monkeypatch.setattr(plexdb.time, "sleep", lambda *_args, **_kw: None)
    count = read_plex(
        db,
        lambda connection: connection.execute(
            "SELECT COUNT(*) FROM media_parts"
        ).fetchone()[0],
    )
    assert count == 1
    assert calls["n"] == 2


def test_read_plex_does_not_retry_not_a_database(tmp_path, monkeypatch):
    db = tmp_path / "plex.db"
    db.write_bytes(b"not a sqlite database")
    sleeps: list[float] = []
    monkeypatch.setattr(plexdb.time, "sleep", lambda delay: sleeps.append(delay))
    started = time.monotonic()
    with pytest.raises(OSError, match="busy or unreadable"):
        read_plex(db, lambda connection: connection.execute("SELECT 1").fetchone())
    assert sleeps == []
    assert time.monotonic() - started < 2


def test_read_plex_validates_before_invoking_reader(tmp_path, monkeypatch):
    bad = tmp_path / "not-a-db.db"
    bad.write_bytes(b"not a sqlite database")
    calls = []
    sleeps = []
    monkeypatch.setattr(plexdb.time, "sleep", sleeps.append)
    with pytest.raises(OSError, match="busy or unreadable"):
        read_plex(bad, lambda connection: calls.append(connection))
    assert calls == []
    assert sleeps == []


def test_connect_closes_connection_after_schema_read_failure(tmp_path, monkeypatch):
    from unittest.mock import Mock

    connection = Mock()

    def execute(statement):
        if statement.startswith("SELECT"):
            raise sqlite3.DatabaseError("file is not a database")
        return Mock()

    connection.execute.side_effect = execute
    monkeypatch.setattr(plexdb.sqlite3, "connect", lambda *args, **kwargs: connection)

    with pytest.raises(sqlite3.DatabaseError, match="not a database"):
        plexdb._connect(tmp_path / "broken.db")
    connection.close.assert_called_once_with()


def test_plex_parts_by_item_reads_live_wal_db(tmp_path):
    db = tmp_path / "plex.db"
    connection = sqlite3.connect(db)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(
            """
            CREATE TABLE metadata_items (id INTEGER PRIMARY KEY, deleted_at INTEGER);
            CREATE TABLE media_items (
                id INTEGER PRIMARY KEY, metadata_item_id INTEGER,
                width INTEGER, height INTEGER, deleted_at INTEGER
            );
            CREATE TABLE media_parts (
                id INTEGER PRIMARY KEY, media_item_id INTEGER,
                file TEXT, deleted_at INTEGER
            );
            INSERT INTO metadata_items(id, deleted_at) VALUES (1, NULL);
            INSERT INTO media_items(id, metadata_item_id, width, height, deleted_at)
                VALUES (1, 1, 1920, 800, NULL);
            INSERT INTO media_parts(id, media_item_id, file, deleted_at)
                VALUES (1, 1, 'C:/Movies/Example.mkv', NULL);
            """
        )
        connection.commit()
    finally:
        connection.close()
    parts = plex_parts_by_item(db)
    assert 1 in parts
    assert parts[1][0][1] == 1080
