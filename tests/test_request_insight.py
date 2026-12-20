"""Request timeline: who asked, and when it downloads, copies, and appears in Plex."""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

from plex_queue.importer import _videos_under
from plex_queue.ledger import Ledger
from plex_queue.library import Library
from plex_queue.models import Hit
from plex_queue.place import Label
from plex_queue.service import Clarify, FollowUp, Service, request_outcome


def _events(caplog) -> list[dict]:
    return [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == "plex_queue.events"
    ]


def test_backlog_counts_live_downloads_and_files_waiting_on_plex(tmp_path, monkeypatch):
    from plex_queue import importer as importer_mod
    from plex_queue.importer import Importer

    captured = {}
    monkeypatch.setattr(importer_mod, "record_backlog", lambda **kwargs: captured.update(kwargs))
    ledger = Ledger(tmp_path / "imports.json")
    live = "ab" * 20
    gone = "cd" * 20
    copied = "ef" * 20
    for digest, title in ((live, "Live"), (gone, "Gone"), (copied, "Disk")):
        ledger.remember(digest, Label("movie", title, 2020), requested_by=1, requester_name="Sam")
    ledger.mark(copied, status="imported", copied_at="2026-01-01T00:00:00+00:00", dest=str(tmp_path / "Disk"))

    class Deluge:
        def list_torrents(self):
            return [type("Torrent", (), {"hash": live})()]

    holder = type("Holder", (), {"ledger": ledger, "deluge": Deluge()})()
    Importer._publish_backlog(holder)
    assert captured == {"downloading": 1, "awaiting_plex": 1}


def test_request_outcome_buckets():
    assert request_outcome("Not in the library. Queued", added=True) == "queued"
    assert request_outcome("2 already covered, 1 queued.", added=True) == "queued"
    assert request_outcome("Already in Deluge (Downloading, 40%): Show", added=False) == "already_downloading"
    assert request_outcome("You already have all 3. Check Plex.", added=False) == "already_have"
    assert request_outcome("Nothing matched that title.", added=False) == "nothing"
    assert request_outcome("Hourly limit reached", added=False) == "limited"
    assert request_outcome(Clarify("x", "movie or a TV show"), added=False) == "clarify"
    assert request_outcome(FollowUp("x", "Tell me a season", "season"), added=False) == (
        "need_input"
    )
    assert request_outcome("Something odd happened", added=False) == "other"


def test_ledger_stamps_the_requester_once(tmp_path):
    ledger = Ledger(tmp_path / "imports.json")
    digest = "ab" * 20
    ledger.remember(
        digest, Label("show", "I Spy", season=1),
        requested_by=42, requester_name="Ada (@ada)",
    )
    first = ledger.state(digest)
    assert first["requested_by"] == 42
    assert first["requester_name"] == "Ada (@ada)"
    assert first["requested_at"]
    ledger.remember(
        digest, Label("show", "I Spy", season=1),
        requested_by=42, requester_name="Ada Renamed",
    )
    again = ledger.state(digest)
    assert again["requested_at"] == first["requested_at"]
    assert again["requester_name"] == "Ada (@ada)"
    ledger.remember(
        "cd" * 20, Label("movie", "Secret", 2020),
        requested_by=3, requester_name=r"D:\Movies\secret",
    )
    assert ledger.state("cd" * 20)["requester_name"] == "[path]"
    ledger.mark(digest, requested_at="2000-01-01T00:00:00+00:00", requester_name="nope", status="copied")
    stuck = ledger.state(digest)
    assert stuck["requested_at"] == first["requested_at"]
    assert stuck["requester_name"] == "Ada (@ada)"
    assert stuck["status"] == "copied"


def test_videos_under_stays_inside_roots_and_skips_symlinks(tmp_path):
    root = tmp_path / "Movies"
    show = root / "Example"
    show.mkdir(parents=True)
    video = show / "Example.mkv"
    video.write_bytes(b"x")
    outside = tmp_path / "secret.mkv"
    outside.write_bytes(b"no")
    link = show / "linked.mkv"
    link.symlink_to(outside)
    assert _videos_under(show, [root]) == [str(video)]
    assert _videos_under(outside, [root]) == []


def test_request_records_who_queued_it(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="plex_queue.events")
    library = Library(None, [])
    library.loaded = True
    ledger = Ledger(tmp_path / "imports.json")
    digest = "cd" * 20

    class Deluge:
        def list_torrents(self):
            return []

        def add_magnet(self, magnet):
            self.magnet = magnet

    class Search:
        def search(self, query, match_as=None):
            return [Hit("Example.Story.2019.1080p", digest, 12, 1)]

    Service(library, Search(), Deluge(), ledger=ledger).request(
        "Example Story", kind="movie", user_id=7, requester_name="Sam",
    )
    state = ledger.state(digest)
    assert state["requested_by"] == 7
    assert state["requester_name"] == "Sam"
    assert state["requested_at"]
    names = [item["event"] for item in _events(caplog)]
    assert "request.queued" in names
    assert "request" in names
    queued = next(item for item in _events(caplog) if item["event"] == "request.queued")
    assert queued["requester"] == "Sam"
    assert queued["user_id"] == 7
    assert queued["title"] == "Example Story"
    assert queued["torrent_id"] == digest[:8]
    assert ":\\" not in json.dumps(queued)
    summary = next(item for item in _events(caplog) if item["event"] == "request")
    assert summary["outcome"] == "queued"
    assert summary["queued"] == 1
    assert summary["requester"] == "Sam"


def test_orphan_deluge_repair_is_not_counted_as_a_new_queue(tmp_path, caplog):
    from plex_queue.models import Torrent

    caplog.set_level(logging.INFO, logger="plex_queue.events")
    library = Library(None, [])
    library.loaded = True
    ledger = Ledger(tmp_path / "imports.json")
    digest = "ab" * 20
    # Prior add was accepted by Deluge but ledger remember failed.
    ledger.note_orphan(digest, 7)
    existing = Torrent(digest, "Example.Story.2019.1080p", "Downloading", 40.0, 0, 0)

    class Deluge:
        def list_torrents(self):
            return [existing]

        def add_magnet(self, magnet):
            raise AssertionError("should not add again")

    class Search:
        def search(self, query, match_as=None):
            return [Hit("Example.Story.2019.1080p", digest, 12, 1)]

    text = Service(library, Search(), Deluge(), ledger=ledger).request(
        "Example Story", kind="movie", user_id=7, requester_name="Sam",
    )
    assert "already in deluge" in text.lower()
    state = ledger.state(digest)
    assert state["requested_by"] == 7
    assert state["requester_name"] == "Sam"
    assert state["requested_at"]
    names = [item["event"] for item in _events(caplog)]
    assert "request.queued" not in names
    summary = next(item for item in _events(caplog) if item["event"] == "request")
    assert summary["outcome"] == "already_downloading"
    assert summary["queued"] == 0


def test_import_times_download_copy_and_plex(tmp_path, caplog):
    from plex_queue.importer import Importer
    from plex_queue.place import Download, RemoteFile

    caplog.set_level(logging.INFO, logger="plex_queue.events")
    movies = tmp_path / "Movies"
    movies.mkdir()
    digest = "ee" * 20
    download = Download(digest, "Example.Story.2019.mkv", "/home/ttt/Downloads", (
        RemoteFile("Example.Story.2019.mkv", 5),
    ))

    class Transport:
        def fetch(self, remote, local, size):
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(b"hello")

    class Deluge:
        def snapshot(self):
            return [download], {digest}

        def remove_hash(self, info_hash):
            return None

        def list_torrents(self):
            return []

    class Plex:
        def refresh_dirs(self, directories):
            return [f"Asked Plex to scan {directory}." for directory in directories], list(directories)

    importer = Importer(
        deluge=Deluge(),
        ledger=Ledger(tmp_path / "imports.json"),
        movie_dirs=[movies],
        show_dirs=[],
        margin=0,
        transport=Transport(),
        plex=Plex(),
        notify=lambda text: None,
        reachable=lambda: True,
        free_of=lambda path: 100 * 1024 ** 3,
    )
    importer.ledger.remember(
        digest, Label("movie", "Example Story", 2019),
        requested_by=9, requester_name="Sam",
    )
    importer.cycle(notify=False)
    state = importer.ledger.state(digest)
    assert state["download_done_at"]
    assert state["copied_at"]
    assert state["status"] == "imported"
    events = _events(caplog)
    kinds = [item["event"] for item in events]
    assert "request.downloaded" in kinds
    assert "request.transferred" in kinds
    transferred = next(item for item in events if item["event"] == "request.transferred")
    assert transferred["requester"] == "Sam"
    assert transferred["user_id"] == 9
    assert "duration_ms" in transferred
    assert "transfer_ms" in transferred
    assert "[path]" not in json.dumps(transferred)
    assert "Example.Story" not in json.dumps(transferred)

    landed = movies / "Example Story (2019)" / "Example.Story.2019.mkv"
    assert landed.is_file()
    # An older file already in this folder must not count as this request.
    (landed.parent / "older.mkv").write_bytes(b"old")
    db = tmp_path / "plex.db"
    connection = sqlite3.connect(db)
    connection.executescript(
        """
        CREATE TABLE metadata_items (id INTEGER PRIMARY KEY, deleted_at INTEGER);
        CREATE TABLE media_items (
            id INTEGER PRIMARY KEY, metadata_item_id INTEGER,
            deleted_at INTEGER, width INTEGER, height INTEGER
        );
        CREATE TABLE media_parts (
            id INTEGER PRIMARY KEY, media_item_id INTEGER,
            deleted_at INTEGER, file TEXT
        );
        """
    )
    connection.execute("INSERT INTO metadata_items (id, deleted_at) VALUES (1, NULL)")
    connection.execute(
        "INSERT INTO media_items (id, metadata_item_id, deleted_at, width, height) "
        "VALUES (1, 1, NULL, 1920, 1080)"
    )
    connection.execute(
        "INSERT INTO media_parts (id, media_item_id, deleted_at, file) VALUES (1, 1, NULL, ?)",
        (str(landed),),
    )
    connection.commit()
    connection.close()
    importer.plex_db = db
    importer.cycle(notify=False)
    seen = importer.ledger.state(digest)
    assert seen["plex_seen_at"]
    on_plex = next(item for item in _events(caplog) if item["event"] == "request.on_plex")
    assert on_plex["requester"] == "Sam"
    assert on_plex["files"] == 1
    assert on_plex["duration_ms"] >= 0
    assert str(movies) not in json.dumps(on_plex)
