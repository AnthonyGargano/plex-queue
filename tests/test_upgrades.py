from __future__ import annotations

import sqlite3
from pathlib import Path

from plex_queue.access import Access
from plex_queue.config import Config
from plex_queue.decide import decide
from plex_queue.importer import Importer
from plex_queue.ledger import Ledger
from plex_queue.library import Library
from plex_queue.models import Copy, Hit
from plex_queue.place import CopyJob, Download, Label, RemoteFile
from plex_queue.service import Service
from plex_queue.upgrades import move_to_trash, plex_new_is_best, trash_path, video_locals


def test_video_locals_keeps_every_episode_in_a_season_pack(tmp_path):
    jobs = [
        CopyJob("/r/e1.mkv", tmp_path / "S01E01.mkv", 100),
        CopyJob("/r/e2.mkv", tmp_path / "S01E02.mkv", 200),
        CopyJob("/r/e1.srt", tmp_path / "S01E01.srt", 10),
        CopyJob("/r/sample.mkv", tmp_path / "S01E01.sample.mkv", 50),
    ]
    paths = video_locals(jobs)
    assert paths == [str(tmp_path / "S01E02.mkv"), str(tmp_path / "S01E01.mkv")]


def test_ledger_stores_replace_path(tmp_path):
    ledger = Ledger(tmp_path / "imports.json")
    digest = "ab" * 20
    ledger.remember(
        digest,
        Label("movie", "The Bourne Identity", 2002),
        replace_path=str(tmp_path / "old.mkv"),
        replace_height=384,
    )
    state = ledger.state(digest)
    assert state["replace_path"].endswith("old.mkv")
    assert state["replace_height"] == 384
    assert state["upgrade_status"] == "awaiting_import"


def test_plex_new_is_best_requires_new_file_at_min_height(tmp_path):
    db = tmp_path / "plex.db"
    old = str(tmp_path / "old.mkv")
    new = str(tmp_path / "new.mkv")
    _plex_versions(db, [
        (1, old, 900, 384),
        (1, new, 1920, 800),
    ])
    assert plex_new_is_best(db, [new], 1080, replace_path=old, replace_height=384) is True
    assert plex_new_is_best(db, [old], 1080, replace_path=old, replace_height=384) is False


def test_plex_new_is_best_requires_same_metadata_item(tmp_path):
    db = tmp_path / "plex.db"
    old = str(tmp_path / "old.mkv")
    other = str(tmp_path / "other.mkv")
    _plex_versions(db, [
        (1, old, 900, 384),
        (2, other, 1920, 800),
    ])
    assert plex_new_is_best(db, [other], 1080, replace_path=old, replace_height=384) is False


def test_plex_new_is_best_allows_upgrade_when_higher_version_already_exists(tmp_path):
    db = tmp_path / "plex.db"
    old = str(tmp_path / "old.mkv")
    mid = str(tmp_path / "mid.mkv")
    uhd = str(tmp_path / "uhd.mkv")
    _plex_versions(db, [
        (1, old, 900, 384),
        (1, mid, 1920, 800),
        (1, uhd, 3840, 1600),
    ])
    assert plex_new_is_best(db, [mid], 1080, replace_path=old, replace_height=384) is True


def test_plex_new_is_best_rejects_equal_height_duplicate(tmp_path):
    db = tmp_path / "plex.db"
    old = str(tmp_path / "old.mkv")
    twin = str(tmp_path / "twin.mkv")
    _plex_versions(db, [
        (1, old, 1920, 800),
        (1, twin, 1920, 800),
    ])
    assert plex_new_is_best(db, [twin], 1080, replace_path=old, replace_height=1080) is False


def test_plex_new_is_best_waits_until_new_file_is_indexed(tmp_path):
    db = tmp_path / "plex.db"
    old = str(tmp_path / "old.mkv")
    new = str(tmp_path / "new.mkv")
    _plex_versions(db, [(1, old, 900, 384)])
    assert plex_new_is_best(db, [new], 1080, replace_path=old, replace_height=384) is False


def test_request_remembers_replace_path_for_upgrades(tmp_path):
    movies = tmp_path / "Movies"
    movies.mkdir()
    old = movies / "The Bourne Identity (2002).mkv"
    old.write_bytes(b"sd")
    library = Library(None, [movies])
    library.loaded = True
    library.copies = [
        Copy("movie", "The Bourne Identity", 2002, None, None, None, 384, str(old), ("bourne", "identity")),
    ]
    ledger = Ledger(tmp_path / "imports.json")
    digest = "cd" * 20

    class Deluge:
        def list_torrents(self):
            return []

        def add_magnet(self, magnet):
            self.magnet = magnet

    class Search:
        def search(self, query, match_as=None):
            return [Hit("The.Bourne.Identity.2002.1080p.BluRay", digest, 20, 1)]

    service = Service(
        library, Search(), Deluge(), ledger=ledger, roots=[movies],
    )
    text = service.request("The Bourne Identity 2002", kind="movie")
    assert "upgrade" in text.lower() or "384" in text
    state = ledger.state(digest)
    assert state["replace_path"] == str(old)
    assert state["replace_height"] == 384


def test_auto_drop_upgrade_when_plex_confirms(tmp_path):
    movies = tmp_path / "Movies"
    trash = tmp_path / "trash"
    old_dir = movies / "Example (2019) [DVDRip]"
    new_dir = movies / "Example (2019)"
    old_dir.mkdir(parents=True)
    new_dir.mkdir(parents=True)
    old = old_dir / "Example (2019).avi"
    old_sub = old_dir / "Example (2019).eng.srt"
    poster = old_dir / "poster.jpg"
    new = new_dir / "Example.2019.1080p.BluRay.mkv"
    old.write_bytes(b"old")
    old_sub.write_bytes(b"sub")
    poster.write_bytes(b"jpg")
    new.write_bytes(b"new")
    db = tmp_path / "plex.db"
    _plex_versions(db, [
        (1, str(old), 900, 384),
        (1, str(new), 1920, 800),
    ])
    digest = "ef" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(
        digest,
        Label("movie", "Example", 2019),
        replace_path=str(old),
        replace_height=384,
    )
    ledger.mark(
        digest,
        status="imported",
        dest=str(new_dir),
        scanned=True,
        new_paths=[str(new)],
        upgrade_status="awaiting_plex",
    )
    library = Library(None, [movies])
    library.loaded = True
    library.copies = [
        Copy("movie", "Example", 2019, None, None, None, 384, str(old), ("example",)),
        Copy("movie", "Example", 2019, None, None, None, 1080, str(new), ("example",)),
    ]
    refreshed: list[Path] = []

    class Plex:
        def refresh_dirs(self, directories):
            refreshed.extend(directories)
            return [], list(directories)

    importer = Importer(
        deluge=_EmptyDeluge(),
        ledger=ledger,
        movie_dirs=[movies],
        show_dirs=[movies],
        margin=0,
        transport=None,
        plex=Plex(),
        notify=lambda text: None,
        reachable=lambda: True,
        library=library,
        plex_db=db,
        min_height=1080,
        library_roots=[movies],
        trash_dir=trash,
        recycle=False,
    )
    notes = importer.cycle(notify=False)
    assert ledger.state(digest)["upgrade_status"] == "trashed"
    assert not old.exists()
    assert not old_dir.exists()
    assert new.exists()
    assert [copy.path for copy in library.copies] == [str(new)]
    assert old_dir in refreshed
    assert any("Upgraded Example (2019) (384p → 1080p)" in note for note in notes)


def test_manual_upgrade_review_mode_keeps_pending_when_auto_drop_disabled(tmp_path):
    movies = tmp_path / "Movies"
    movies.mkdir()
    old = movies / "old.mkv"
    new = movies / "new.mkv"
    old.write_bytes(b"old")
    new.write_bytes(b"new")
    db = tmp_path / "plex.db"
    _plex_versions(db, [
        (1, str(old), 900, 384),
        (1, str(new), 1920, 800),
    ])
    digest = "ef" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(
        digest,
        Label("movie", "Example", 2019),
        replace_path=str(old),
        replace_height=384,
    )
    ledger.mark(
        digest,
        status="imported",
        dest=str(movies),
        scanned=True,
        new_paths=[str(new)],
        upgrade_status="awaiting_plex",
    )
    importer = Importer(
        deluge=_EmptyDeluge(),
        ledger=ledger,
        movie_dirs=[movies],
        show_dirs=[movies],
        margin=0,
        transport=None,
        plex=_NoPlex(),
        notify=lambda text: None,
        reachable=lambda: True,
        plex_db=db,
        min_height=1080,
        library_roots=[movies],
        auto_drop_upgrades=False,
    )
    notes = importer.cycle(notify=False)
    assert ledger.state(digest)["upgrade_status"] == "pending"
    assert old.exists()
    assert any("Upgrade ready for review" in note for note in notes)


def test_auto_drop_refuses_when_new_file_missing_on_disk(tmp_path):
    movies = tmp_path / "Movies"
    trash = tmp_path / "trash"
    movies.mkdir()
    old = movies / "old.mkv"
    missing_new = movies / "new.mkv"
    old.write_bytes(b"old")
    db = tmp_path / "plex.db"
    _plex_versions(db, [
        (1, str(old), 900, 384),
        (1, str(missing_new), 1920, 1080),
    ])
    digest = "ab" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(
        digest,
        Label("movie", "Example", 2019),
        replace_path=str(old),
        replace_height=384,
    )
    ledger.mark(
        digest,
        status="imported",
        dest=str(movies),
        scanned=True,
        new_paths=[str(missing_new)],
        upgrade_status="awaiting_plex",
    )
    importer = Importer(
        deluge=_EmptyDeluge(),
        ledger=ledger,
        movie_dirs=[movies],
        show_dirs=[movies],
        margin=0,
        transport=None,
        plex=_NoPlex(),
        notify=lambda text: None,
        reachable=lambda: True,
        plex_db=db,
        min_height=1080,
        library_roots=[movies],
        trash_dir=trash,
        recycle=False,
    )
    importer.cycle(notify=False)
    assert old.exists()
    assert ledger.state(digest)["upgrade_status"] == "awaiting_plex"


def test_auto_drop_season_pack_waits_for_scan_then_drops_all_weak_episodes(tmp_path):
    shows = tmp_path / "Shows"
    trash = tmp_path / "trash"
    old_s1 = shows / "Old Show (2005)" / "Season 1"
    new_s1 = shows / "Old Show" / "Season 01"
    old_s1.mkdir(parents=True)
    new_s1.mkdir(parents=True)
    old_e1 = old_s1 / "Old Show - S01E01.avi"
    old_e2 = old_s1 / "Old Show - S01E02.avi"
    old_e3_hd = old_s1 / "Old Show - S01E03.mkv"
    new_e1 = new_s1 / "Old.Show.S01E01.1080p.mkv"
    new_e2 = new_s1 / "Old.Show.S01E02.1080p.mkv"
    new_e3 = new_s1 / "Old.Show.S01E03.2160p.mkv"
    for path in (old_e1, old_e2, old_e3_hd, new_e1, new_e2, new_e3):
        path.write_bytes(b"video")
    db = tmp_path / "plex.db"
    # First cycle: Plex has only indexed E01 of the new pack so far.
    _plex_versions(db, [
        (10, str(old_e1), 640, 352),
        (10, str(new_e1), 1920, 1080),
        (11, str(old_e2), 640, 352),
        (12, str(old_e3_hd), 1920, 1080),
    ])
    digest = "cd" * 20
    ledger = Ledger(tmp_path / "imports.json")
    # Legacy row shape: only replace_path (E01) was recorded at queue time.
    ledger.remember(
        digest,
        Label("show", "Old Show", 2005, season=1, episode=None),
        replace_path=str(old_e1),
        replace_height=352,
    )
    ledger.mark(
        digest,
        status="imported",
        dest=str(new_s1),
        scanned=True,
        new_paths=[str(new_e1), str(new_e2), str(new_e3)],
        upgrade_status="awaiting_plex",
    )
    importer = Importer(
        deluge=_EmptyDeluge(),
        ledger=ledger,
        movie_dirs=[shows],
        show_dirs=[shows],
        margin=0,
        transport=None,
        plex=_NoPlex(),
        notify=lambda text: None,
        reachable=lambda: False,  # VM is asleep; local Plex check still runs!
        plex_db=db,
        min_height=1080,
        library_roots=[shows],
        trash_dir=trash,
        recycle=False,
    )
    first = importer.cycle(notify=False)
    assert first == []
    assert ledger.state(digest)["upgrade_status"] == "awaiting_plex"
    assert old_e1.exists() and old_e2.exists()

    # Second cycle: Plex finished indexing the pack.
    db.unlink()
    _plex_versions(db, [
        (10, str(old_e1), 640, 352),
        (10, str(new_e1), 1920, 1080),
        (11, str(old_e2), 640, 352),
        (11, str(new_e2), 1920, 1080),
        (12, str(old_e3_hd), 1920, 1080),
        (12, str(new_e3), 3840, 2160),
    ])
    second = importer.cycle(notify=False)
    assert ledger.state(digest)["upgrade_status"] == "trashed"
    assert not old_e1.exists()
    assert not old_e2.exists()
    # Episode 3 already met min_height (1080p) — never dropped as an unrecorded sibling.
    assert old_e3_hd.exists()
    assert any("moved 2 old episode file(s)" in note for note in second)


def test_double_episode_file_waits_for_both_episodes_replaced(tmp_path):
    db = tmp_path / "plex.db"
    combined = str(tmp_path / "S01E01-E02.avi")
    new_e1 = str(tmp_path / "S01E01.mkv")
    new_e2 = str(tmp_path / "S01E02.mkv")
    _plex_versions(db, [
        (1, combined, 640, 360),
        (1, new_e1, 1920, 1080),
        (2, combined, 640, 360),
    ])
    assert plex_new_is_best(db, [new_e1], 1080, replace_path=combined, replace_height=360) is False
    db.unlink()
    _plex_versions(db, [
        (1, combined, 640, 360),
        (1, new_e1, 1920, 1080),
        (2, combined, 640, 360),
        (2, new_e2, 1920, 1080),
    ])
    assert plex_new_is_best(db, [new_e1, new_e2], 1080, replace_path=combined, replace_height=360) is True


def test_season_request_records_all_weak_episode_replace_paths(tmp_path):
    shows = tmp_path / "Shows"
    s1 = shows / "Midnight Garden" / "Season 1"
    s1.mkdir(parents=True)
    e1 = s1 / "Midnight Garden S01E01.avi"
    e2 = s1 / "Midnight Garden S01E02.avi"
    e3 = s1 / "Midnight Garden S01E03.mkv"
    for path in (e1, e2, e3):
        path.write_bytes(b"v")
    library = Library(None, [shows])
    library.loaded = True
    library.copies = [
        Copy("episode", "E1", None, "Midnight Garden", 1, 1, 360, str(e1), ("midnight","garden")),
        Copy("episode", "E2", None, "Midnight Garden", 1, 2, 480, str(e2), ("midnight","garden")),
        Copy("episode", "E3", None, "Midnight Garden", 1, 3, 1080, str(e3), ("midnight","garden")),
    ]
    ledger = Ledger(tmp_path / "imports.json")
    digest = "77" * 20

    class Deluge:
        def list_torrents(self):
            return []

        def add_magnet(self, magnet):
            self.magnet = magnet

    class Search:
        def search(self, query, match_as=None):
            return [Hit("Midnight.Garden.S01.1080p.BluRay", digest, 25, 1)]

    service = Service(
        library, Search(), Deluge(), ledger=ledger, roots=[shows],
    )
    service.request("Midnight Garden S01", kind="show")
    state = ledger.state(digest)
    assert state["replace_path"] == str(e1)
    assert set(state["replace_paths"]) == {str(e1), str(e2)}
    assert str(e3) not in state["replace_paths"]


def test_auto_drop_retries_quietly_after_locked_file_failure(tmp_path, monkeypatch):
    movies = tmp_path / "Movies"
    trash = tmp_path / "trash"
    movies.mkdir()
    old = movies / "old.mkv"
    new = movies / "new.mkv"
    old.write_bytes(b"old")
    new.write_bytes(b"new")
    db = tmp_path / "plex.db"
    _plex_versions(db, [
        (1, str(old), 900, 384),
        (1, str(new), 1920, 1080),
    ])
    digest = "99" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(
        digest,
        Label("movie", "Example", 2019),
        replace_path=str(old),
        replace_height=384,
    )
    ledger.mark(
        digest,
        status="imported",
        dest=str(movies),
        scanned=True,
        new_paths=[str(new)],
        upgrade_status="awaiting_plex",
    )
    importer = Importer(
        deluge=_EmptyDeluge(),
        ledger=ledger,
        movie_dirs=[movies],
        show_dirs=[movies],
        margin=0,
        transport=None,
        plex=_NoPlex(),
        notify=lambda text: None,
        reachable=lambda: True,
        plex_db=db,
        min_height=1080,
        library_roots=[movies],
        trash_dir=trash,
        recycle=False,
    )
    real_move = move_to_trash
    blocked = {"fail": True}

    def flaky_move(*args, **kwargs):
        if blocked["fail"]:
            raise OSError("file is in use")
        return real_move(*args, **kwargs)

    monkeypatch.setattr("plex_queue.upgrades.move_to_trash", flaky_move)
    first = importer.cycle(notify=False)
    assert any("could not drop old copy yet" in note for note in first)
    assert ledger.state(digest)["upgrade_status"] == "pending"
    assert old.exists()

    # Same error next cycle does not spam again.
    second = importer.cycle(notify=False)
    assert second == []

    # File unlocked: next cycle finishes automatically.
    blocked["fail"] = False
    third = importer.cycle(notify=False)
    assert not old.exists()
    assert ledger.state(digest)["upgrade_status"] == "trashed"
    assert any("Upgraded Example (2019)" in note for note in third)


def test_keep_prevents_trashing_race(tmp_path):
    ledger = Ledger(tmp_path / "imports.json")
    digest = "aa" * 20
    ledger.remember(
        digest,
        Label("movie", "Example", 2019),
        replace_path=str(tmp_path / "old.mkv"),
        replace_height=480,
    )
    assert ledger.keep_upgrade_if_open(digest, {"awaiting_import", "awaiting_plex", "pending"}) is True
    assert ledger.claim_upgrade_drop(digest, {"awaiting_import", "awaiting_plex", "pending"}) is None
    assert ledger.state(digest)["upgrade_status"] == "kept"


def test_malformed_plex_db_does_not_abort_import_cycle(tmp_path):
    movies = tmp_path / "Movies"
    movies.mkdir()
    old = movies / "old.mkv"
    new = movies / "new.mkv"
    old.write_bytes(b"old")
    new.write_bytes(b"new")
    db = tmp_path / "plex.db"
    # Not a SQLite file — mimics a torn live read ("database disk image is malformed").
    db.write_bytes(b"not a sqlite database")
    digest = "ee" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(
        digest,
        Label("movie", "Example", 2019),
        replace_path=str(old),
        replace_height=384,
    )
    ledger.mark(
        digest,
        status="imported",
        dest=str(movies),
        scanned=True,
        new_paths=[str(new)],
        upgrade_status="awaiting_plex",
    )
    importer = Importer(
        deluge=_EmptyDeluge(),
        ledger=ledger,
        movie_dirs=[movies],
        show_dirs=[movies],
        margin=0,
        transport=None,
        plex=_NoPlex(),
        notify=lambda text: None,
        reachable=lambda: True,
        plex_db=db,
        min_height=1080,
        library_roots=[movies],
    )
    notes = importer.cycle(notify=False)
    assert not any("Import cycle stopped early" in note for note in notes)
    assert any("Skipped upgrade checks this cycle" in note for note in notes)
    assert ledger.state(digest)["upgrade_status"] == "awaiting_plex"
    again = importer.cycle(notify=False)
    assert not any("Skipped upgrade checks this cycle" in note for note in again)
    assert ledger.state(digest)["upgrade_status"] == "awaiting_plex"
    db.unlink()
    # Readable again, but the new file is not indexed yet — stay awaiting_plex.
    _plex_versions(db, [(1, str(old), 900, 384)])
    recovered = importer.cycle(notify=False)
    assert not any("Skipped upgrade checks this cycle" in note for note in recovered)
    assert ledger.state(digest)["upgrade_status"] == "awaiting_plex"
    db.write_bytes(b"not a sqlite database")
    relapsed = importer.cycle(notify=False)
    assert any("Skipped upgrade checks this cycle" in note for note in relapsed)


def test_malformed_plex_db_does_not_abort_note_files_refresh(tmp_path):
    movies = tmp_path / "Movies"
    movies.mkdir()
    db = tmp_path / "plex.db"
    db.write_bytes(b"not a sqlite database")
    digest = "dd" * 20
    finished = Download(
        digest,
        "Example.2019.mkv",
        "/home/ttt/Downloads",
        (RemoteFile("Example.2019.mkv", 5),),
    )

    class Transport:
        def fetch(self, remote, local, size):
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(b"hello")

    class Deluge:
        def __init__(self):
            self.removed = []

        def snapshot(self):
            return [finished], {digest}

        def remove_hash(self, info_hash):
            self.removed.append(info_hash)

        def list_torrents(self):
            return []

    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(digest, Label("movie", "Example", 2019))
    library = Library(db, [movies])
    importer = Importer(
        deluge=Deluge(),
        ledger=ledger,
        movie_dirs=[movies],
        show_dirs=[movies],
        margin=0,
        transport=Transport(),
        plex=_NoPlex(),
        notify=lambda text: None,
        reachable=lambda: True,
        library=library,
        plex_db=db,
        min_height=1080,
        library_roots=[movies],
    )
    notes = importer.cycle(notify=False)
    assert not any("Import cycle stopped early" in note for note in notes)
    assert ledger.state(digest)["status"] == "imported"
    # Cold Plex-only warm must stay unloaded so find() walks disk next.
    assert not library.loaded
    assert any("Plex index skipped" in note for note in library.notes)
    assert any("Skipped refreshing the local library index" in note for note in notes)
    again = importer.cycle(notify=False)
    assert not any("Skipped refreshing the local library index" in note for note in again)


def test_idle_cycle_stays_quiet_while_upgrades_are_pending(tmp_path):
    movies = tmp_path / "Movies"
    movies.mkdir()
    digest = "ab" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(digest, Label("movie", "Example", 2019))
    ledger.mark(
        digest,
        status="imported",
        dest=str(movies),
        scanned=True,
        upgrade_status="pending",
        new_height=1080,
    )
    notes_sent = []
    importer = Importer(
        deluge=_EmptyDeluge(),
        ledger=ledger,
        movie_dirs=[movies],
        show_dirs=[movies],
        margin=0,
        transport=None,
        plex=_NoPlex(),
        notify=notes_sent.append,
        reachable=lambda: True,
        plex_db=None,
        min_height=1080,
        library_roots=[movies],
    )
    first = importer.cycle(notify=True)
    second = importer.cycle(notify=True)
    assert first == []
    assert second == []
    assert notes_sent == []
    assert ledger.state(digest)["upgrade_status"] == "pending"


def test_drop_moves_old_file_to_trash(tmp_path, monkeypatch):
    movies = tmp_path / "Movies"
    trash = tmp_path / "trash"
    movies.mkdir()
    trash.mkdir()
    old = movies / "Example (2019).mkv"
    old.write_bytes(b"sd")
    digest = "11" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(
        digest,
        Label("movie", "Example", 2019),
        replace_path=str(old),
        replace_height=384,
    )
    ledger.mark(digest, upgrade_status="pending", new_height=1080)
    access = Access(_config(tmp_path, owner_id=7))
    service = Service(
        Library(None, [movies]),
        None,
        None,
        access=access,
        ledger=ledger,
        roots=[movies],
        trash_dir=trash,
    )

    def fake_recycle(path):
        # Keep the unit test out of the real Recycle Bin on Windows.
        target = trash / path.name
        path.replace(target)

    monkeypatch.setattr("plex_queue.upgrades._send_to_recycle_bin", fake_recycle)
    assert "Only the owner" in service.drop_upgrade(digest[:6], user_id=99)
    text = service.drop_upgrade(digest[:6], user_id=7)
    assert "Moved old copy" in text
    assert not old.exists()
    assert ledger.state(digest)["upgrade_status"] == "trashed"
    assert list(trash.iterdir())


def test_keep_clears_pending_without_moving(tmp_path):
    movies = tmp_path / "Movies"
    movies.mkdir()
    old = movies / "Example (2019).mkv"
    old.write_bytes(b"sd")
    digest = "22" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(
        digest,
        Label("movie", "Example", 2019),
        replace_path=str(old),
        replace_height=480,
    )
    ledger.mark(digest, upgrade_status="pending")
    access = Access(_config(tmp_path, owner_id=7))
    service = Service(
        Library(None, [movies]),
        None,
        None,
        access=access,
        ledger=ledger,
        roots=[movies],
        trash_dir=tmp_path / "trash",
    )
    text = service.keep_upgrade(digest[:6], user_id=7)
    assert "Kept" in text
    assert old.exists()
    assert ledger.state(digest)["upgrade_status"] == "kept"


def test_trash_path_stays_inside_trash_dir(tmp_path):
    trash = tmp_path / "trash"
    source = tmp_path / "Movies" / "Example.mkv"
    source.parent.mkdir()
    source.write_bytes(b"x")
    dest = trash_path(source, trash, title="Example", year=2019)
    assert dest.parent == trash
    moved = move_to_trash(
        source, trash, [tmp_path / "Movies"], title="Example", year=2019, recycle=False,
    )
    assert moved.parent.resolve() == trash.resolve()
    assert not source.exists()


def test_move_to_trash_can_use_recycle_bin(tmp_path, monkeypatch):
    movies = tmp_path / "Movies"
    movies.mkdir()
    source = movies / "Example.mkv"
    source.write_bytes(b"x")
    calls = []

    def fake_recycle(path):
        calls.append(path)
        path.unlink()

    monkeypatch.setattr("plex_queue.upgrades._send_to_recycle_bin", fake_recycle)
    dest = move_to_trash(source, None, [movies], recycle=True)
    assert dest.name == "(Recycle Bin)"
    assert calls and calls[0] == source
    assert not source.exists()


def test_move_to_trash_refuses_symlinks(tmp_path, monkeypatch):
    movies = tmp_path / "Movies"
    movies.mkdir()
    target = tmp_path / "secret.mkv"
    target.write_bytes(b"secret")
    link = movies / "Example.mkv"
    try:
        link.symlink_to(target)
    except OSError:
        # Windows may require Developer Mode / admin for file symlinks.
        return
    calls = []
    monkeypatch.setattr(
        "plex_queue.upgrades._send_to_recycle_bin",
        lambda path: calls.append(path),
    )
    try:
        move_to_trash(link, None, [movies], recycle=True)
        assert False, "expected OSError for symlink"
    except OSError as exc:
        assert "symlink" in str(exc).casefold()
    assert calls == []
    assert target.exists()


def test_decide_marks_replacing_copy():
    old = Copy("movie", "Example", 2019, None, None, None, 480, "old.mkv", ("example",))
    hit = Hit("Example.2019.1080p", "ab" * 20, 5, 1)
    decision = decide([old], [hit], 1080)
    assert decision.replacing is old


def _plex_versions(db: Path, rows: list[tuple[int, str, int, int]]) -> None:
    connection = sqlite3.connect(db)
    try:
        connection.executescript(
            """
            CREATE TABLE metadata_items (
                id INTEGER PRIMARY KEY, deleted_at INTEGER
            );
            CREATE TABLE media_items (
                id INTEGER PRIMARY KEY, metadata_item_id INTEGER,
                width INTEGER, height INTEGER, deleted_at INTEGER
            );
            CREATE TABLE media_parts (
                id INTEGER PRIMARY KEY, media_item_id INTEGER,
                file TEXT, deleted_at INTEGER
            );
            """
        )
        meta_ids = sorted({row[0] for row in rows})
        for meta_id in meta_ids:
            connection.execute(
                "INSERT INTO metadata_items (id, deleted_at) VALUES (?, NULL)",
                (meta_id,),
            )
        for index, (meta_id, file_path, width, height) in enumerate(rows, start=1):
            connection.execute(
                "INSERT INTO media_items (id, metadata_item_id, width, height, deleted_at) "
                "VALUES (?, ?, ?, ?, NULL)",
                (index, meta_id, width, height),
            )
            connection.execute(
                "INSERT INTO media_parts (id, media_item_id, file, deleted_at) "
                "VALUES (?, ?, ?, NULL)",
                (index, index, file_path),
            )
        connection.commit()
    finally:
        connection.close()


class _EmptyDeluge:
    def snapshot(self):
        return [], set()

    def remove_hash(self, info_hash):
        return None

    def list_torrents(self):
        return []


class _NoPlex:
    def refresh_dirs(self, directories):
        return [], []


def _config(tmp_path: Path, owner_id: int = 0) -> Config:
    return Config(
        path=tmp_path / "config.yaml",
        token="token",
        setup_secret="secret-secret-16",
        owner_id=owner_id,
        allowed_user_ids=(),
        deluge_username="localclient",
        deluge_password="pw",
        deluge_download_location="",
        ssh_host="127.0.0.1",
        ssh_user="ttt",
        ssh_key=tmp_path / "key",
        ssh_local_port=15884,
        ssh_remote_port=58846,
        ssh_known_hosts=tmp_path / "known_hosts",
        ssh_allow_tofu=False,
        min_height=1080,
        plex_db=None,
        roots=(),
        search_endpoint="https://example.test/q.php",
        vm_name="UbuntuClean",
        data_dir=tmp_path / "data",
        movie_dirs=(),
        show_dirs=(),
        trash_dir=None,
        import_margin=0,
        import_every=600,
        tidy_auto=False,
        tidy_history_keep=2000,
        tidy_buckets={},
        guest_hourly_limit=5,
        guest_max_active=3,
        otel_enabled=False,
        otel_endpoint="http://127.0.0.1:4317",
        otel_service_name="plex-queue",
    )


def test_claim_upgrade_drop_does_not_retake_live_trashing_claim(tmp_path):
    ledger = Ledger(tmp_path / "imports.json")
    digest = "bb" * 20
    ledger.remember(
        digest,
        Label("movie", "Example", 2019),
        replace_path=str(tmp_path / "old.mkv"),
        replace_height=480,
    )
    ledger.mark(digest, upgrade_status="pending")
    allowed = {"pending", "trashing"}
    assert ledger.claim_upgrade_drop(digest, allowed) is not None
    assert ledger.state(digest)["upgrade_status"] == "trashing"
    # A concurrent claimer (e.g. the importer during a /drop) must back off.
    assert ledger.claim_upgrade_drop(digest, allowed) is None
    # A claim left behind by a crash is eventually reclaimable.
    ledger.mark(digest, upgrade_claim_owner="previous-process")
    assert ledger.claim_upgrade_drop(digest, allowed) is not None


def test_auto_drop_waits_when_old_copy_has_no_known_resolution(tmp_path):
    movies = tmp_path / "Movies"
    trash = tmp_path / "trash"
    movies.mkdir()
    mystery = movies / "Example.mkv"  # no resolution in the name; Plex has not measured it
    new = movies / "Example.2019.1080p.mkv"
    mystery.write_bytes(b"old")
    new.write_bytes(b"new")
    db = tmp_path / "plex.db"
    _plex_versions(db, [
        (1, str(mystery), 1920, None),
        (1, str(new), 1920, 1080),
    ])
    digest = "cc" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(
        digest,
        Label("movie", "Example", 2019),
        replace_paths=[str(mystery)],
        replace_height=None,
    )
    ledger.mark(
        digest,
        status="imported",
        dest=str(movies),
        scanned=True,
        new_paths=[str(new)],
        upgrade_status="awaiting_plex",
    )
    importer = Importer(
        deluge=_EmptyDeluge(),
        ledger=ledger,
        movie_dirs=[movies],
        show_dirs=[movies],
        margin=0,
        transport=None,
        plex=_NoPlex(),
        notify=lambda text: None,
        reachable=lambda: True,
        plex_db=db,
        min_height=1080,
        library_roots=[movies],
        trash_dir=trash,
        recycle=False,
    )
    importer.cycle(notify=False)
    assert mystery.exists()
    assert ledger.state(digest)["upgrade_status"] != "trashed"


def test_stale_trashing_claim_is_reopened_when_plex_not_ready(tmp_path):
    movies = tmp_path / "Movies"
    movies.mkdir()
    old = movies / "Example.480p.mkv"
    new = movies / "Example.2019.1080p.mkv"
    old.write_bytes(b"old")
    new.write_bytes(b"new")
    db = tmp_path / "plex.db"
    _plex_versions(db, [(1, str(old), 640, 480)])  # new file not indexed yet
    digest = "dd" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(
        digest,
        Label("movie", "Example", 2019),
        replace_path=str(old),
        replace_height=480,
    )
    ledger.mark(
        digest,
        status="imported",
        dest=str(movies),
        scanned=True,
        new_paths=[str(new)],
        upgrade_status="trashing",
        upgrade_claim_owner="previous-process",
    )
    importer = Importer(
        deluge=_EmptyDeluge(),
        ledger=ledger,
        movie_dirs=[movies],
        show_dirs=[movies],
        margin=0,
        transport=None,
        plex=_NoPlex(),
        notify=lambda text: None,
        reachable=lambda: True,
        plex_db=db,
        min_height=1080,
        library_roots=[movies],
        trash_dir=tmp_path / "trash",
        recycle=False,
    )
    importer.cycle(notify=False)
    assert old.exists()
    assert ledger.state(digest)["upgrade_status"] == "awaiting_plex"


def test_live_trashing_claim_is_left_alone_by_importer(tmp_path):
    movies = tmp_path / "Movies"
    movies.mkdir()
    old = movies / "old.mkv"
    new = movies / "new.mkv"
    old.write_bytes(b"old")
    new.write_bytes(b"new")
    db = tmp_path / "plex.db"
    _plex_versions(db, [(1, str(old), 900, 384), (1, str(new), 1920, 1080)])
    digest = "ee" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(
        digest,
        Label("movie", "Example", 2019),
        replace_path=str(old),
        replace_height=384,
    )
    ledger.mark(
        digest,
        status="imported",
        dest=str(movies),
        scanned=True,
        new_paths=[str(new)],
        upgrade_status="pending",
    )
    assert ledger.claim_upgrade_drop(digest, {"pending"}) is not None  # a /drop in flight
    importer = Importer(
        deluge=_EmptyDeluge(),
        ledger=ledger,
        movie_dirs=[movies],
        show_dirs=[movies],
        margin=0,
        transport=None,
        plex=_NoPlex(),
        notify=lambda text: None,
        reachable=lambda: True,
        plex_db=db,
        min_height=1080,
        library_roots=[movies],
        trash_dir=tmp_path / "trash",
        recycle=False,
    )
    assert importer.cycle(notify=False) == []
    assert old.exists()
    assert ledger.state(digest)["upgrade_status"] == "trashing"


def test_mark_upgrade_if_open_does_not_overwrite_keep(tmp_path):
    ledger = Ledger(tmp_path / "imports.json")
    digest = "f1" * 20
    ledger.remember(
        digest,
        Label("movie", "Example", 2019),
        replace_path=str(tmp_path / "old.mkv"),
        replace_height=480,
    )
    assert ledger.keep_upgrade_if_open(digest, {"awaiting_import", "awaiting_plex", "pending"})
    ok = ledger.mark_upgrade_if_open(
        digest, {"awaiting_import", "awaiting_plex", "needs_video", "pending"},
        upgrade_status="awaiting_plex",
    )
    assert ok is False
    assert ledger.state(digest)["upgrade_status"] == "kept"


def test_claim_upgrade_drop_reverts_when_flush_fails(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / "imports.json")
    digest = "f2" * 20
    ledger.remember(
        digest,
        Label("movie", "Example", 2019),
        replace_path=str(tmp_path / "old.mkv"),
        replace_height=480,
    )
    ledger.mark(digest, upgrade_status="pending")

    def boom():
        raise OSError("disk locked")

    monkeypatch.setattr(ledger, "_flush_unlocked", boom)
    try:
        ledger.claim_upgrade_drop(digest, {"pending"})
    except OSError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected OSError")
    assert ledger.state(digest)["upgrade_status"] == "pending"


def test_auto_drop_note_survives_ledger_flush_failure(tmp_path, monkeypatch):
    movies = tmp_path / "Movies"
    trash = tmp_path / "trash"
    movies.mkdir()
    old = movies / "old.mkv"
    new = movies / "new.mkv"
    old.write_bytes(b"old")
    new.write_bytes(b"new")
    db = tmp_path / "plex.db"
    _plex_versions(db, [(1, str(old), 900, 384), (1, str(new), 1920, 1080)])
    digest = "f3" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(
        digest,
        Label("movie", "Example", 2019),
        replace_path=str(old),
        replace_height=384,
    )
    ledger.mark(
        digest,
        status="imported",
        dest=str(movies),
        scanned=True,
        new_paths=[str(new)],
        upgrade_status="awaiting_plex",
    )
    importer = Importer(
        deluge=_EmptyDeluge(),
        ledger=ledger,
        movie_dirs=[movies],
        show_dirs=[movies],
        margin=0,
        transport=None,
        plex=_NoPlex(),
        notify=lambda text: None,
        reachable=lambda: True,
        plex_db=db,
        min_height=1080,
        library_roots=[movies],
        trash_dir=trash,
        recycle=False,
    )
    calls = {"n": 0}
    real_flush = ledger.flush

    def flaky_flush():
        calls["n"] += 1
        if calls["n"] > 1:  # first flush is claim_upgrade_drop's own unlocked write path
            raise OSError("imports.json is locked")
        return real_flush()

    monkeypatch.setattr(ledger, "flush", flaky_flush)
    notes = importer.cycle(notify=False)
    assert not old.exists()
    assert any("Upgraded Example (2019)" in note for note in notes)
    assert not any("Plex database was busy" in note for note in notes)
