"""Identity must be confirmed at import, boost, cleanup, and retirement."""

from pathlib import Path
import sqlite3

from plex_queue.access import Access
from plex_queue.boost import clear_boost_siblings
from plex_queue.config import Config
from plex_queue.importer import Importer
from plex_queue.ledger import Ledger
from plex_queue.library import Library
from plex_queue.models import Copy, Hit, Torrent
from plex_queue.place import Download, Label, RemoteFile
from plex_queue.service import Service


def hit(name, seeders, info_hash):
    return Hit(name, info_hash, seeders, 1)


class _Deluge:
    def __init__(self, torrents=None, finished=None):
        self.torrents = list(torrents or [])
        self.finished = list(finished or [])
        self.added = []
        self.removed = []

    def list_torrents(self):
        return list(self.torrents)

    def add_magnet(self, magnet):
        self.added.append(magnet)

    def remove_hash(self, digest):
        self.removed.append(digest)
        self.torrents = [
            item for item in self.torrents if item.hash.lower() != digest.lower()
        ]
        self.finished = [
            item for item in self.finished if item.hash.lower() != digest.lower()
        ]

    def snapshot(self):
        hashes = {item.hash.lower() for item in self.torrents}
        hashes.update(item.hash.lower() for item in self.finished)
        return list(self.finished), hashes


class _Transport:
    def __init__(self, files):
        self.files = files

    def fetch(self, remote, local, size):
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(self.files[remote])


class _Plex:
    def refresh_dirs(self, directories):
        return [f"Asked Plex to scan {directory}." for directory in directories], list(directories)


def _library(copies=None, roots=None):
    library = Library(None, list(roots or []))
    library.loaded = True
    library.copies = list(copies or [])
    return library


def _importer(tmp_path, deluge, transport, shows, library, free_of=None, **extra):
    return Importer(
        deluge=deluge,
        ledger=Ledger(tmp_path / "imports.json"),
        movie_dirs=shows,
        show_dirs=shows,
        margin=2 * 1024 ** 3,
        transport=transport,
        plex=_Plex(),
        notify=lambda text: None,
        reachable=lambda: True,
        library=library,
        free_of=free_of or (lambda path: 100 * 1024 ** 3),
        **extra,
    )


def _config(tmp_path: Path, owner_id: int = 7) -> Config:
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
        for meta_id in sorted({row[0] for row in rows}):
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


def test_legacy_2005_label_does_not_import_or_remove_a_1963_named_torrent(tmp_path):
    shows = tmp_path / "Shows"
    shows.mkdir()
    digest = "a1" * 20
    download = Download(
        digest, "Doctor.Who.1963.S05E03.1080p", "/home/ttt/Downloads",
        (RemoteFile("Doctor.Who.1963.S05E03.1080p.mkv", 5),),
    )
    transport = _Transport({
        "/home/ttt/Downloads/Doctor.Who.1963.S05E03.1080p.mkv": b"hello",
    })
    deluge = _Deluge(
        torrents=[Torrent(digest, download.name, "Seeding", 100, 0, 0)],
        finished=[download],
    )
    importer = _importer(
        tmp_path, deluge, transport, [shows], _library(roots=[shows]),
    )
    importer.ledger.remember(
        digest, Label("show", "Doctor Who", 2005, season=5, episode=3),
    )
    importer.cycle(notify=False)
    placed_2005 = (
        shows / "Doctor Who (2005)" / "Season 05" / "Doctor.Who.1963.S05E03.1080p.mkv"
    )
    assert not placed_2005.exists()
    assert digest not in deluge.removed
    assert any(item.hash == digest for item in deluge.finished)


def test_stuck_1963_torrent_with_legacy_2005_label_is_not_boosted(tmp_path):
    shows = tmp_path / "Shows"
    shows.mkdir()
    ledger = Ledger(tmp_path / "imports.json")
    stuck = "b1" * 20
    alt = "b2" * 20
    ledger.remember(stuck, Label("show", "Doctor Who", 2005, season=5))
    torrent = Torrent(
        stuck, "Doctor.Who.1963.S05.1080p", "Queued", 0, 0, 0, time_added=1,
    )

    class Search:
        def search(self, query, match_as=None):
            return [
                hit("Doctor.Who.2005.S05.1080p", 40, stuck),
                hit("Doctor.Who.2005.S05.1080p.PROPER", 20, alt),
            ]

    deluge = _Deluge([torrent])
    text = Service(
        _library(roots=[shows]), Search(), deluge, ledger=ledger, roots=[shows],
    ).boost_stuck(user_id=7)
    assert alt not in "".join(deluge.added)
    assert deluge.added == []
    assert "Boosted 1" not in text


def test_manual_drop_does_not_retire_a_persisted_conflicting_replace_path(
    tmp_path, monkeypatch,
):
    shows = tmp_path / "Shows"
    classic = shows / "Doctor Who (1963)" / "Season 5" / "Doctor Who - S05E03.avi"
    classic.parent.mkdir(parents=True)
    classic.write_bytes(b"sd")
    modern = shows / "Doctor Who (2005)" / "Season 05" / "Doctor.Who.2005.S05E03.1080p.mkv"
    modern.parent.mkdir(parents=True)
    modern.write_bytes(b"hd")
    trash = tmp_path / "trash"
    trash.mkdir()
    digest = "c1" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(
        digest,
        Label("show", "Doctor Who", 2005, season=5, episode=3),
        replace_path=str(classic),
        replace_height=480,
    )
    ledger.mark(
        digest,
        status="imported",
        dest=str(modern.parent),
        new_paths=[str(modern)],
        upgrade_status="pending",
        new_height=1080,
    )
    retired = []

    def capture(drops, *args, **kwargs):
        retired.extend(Path(path) for path in drops)
        raise AssertionError("conflicting replacement path reached retirement")

    monkeypatch.setattr("plex_queue.service.retire_replaced_files", capture)
    service = Service(
        _library(
            [
                Copy(
                    "episode", "The Tomb of the Cybermen (3)", 1963, "Doctor Who",
                    5, 3, 480, str(classic),
                ),
            ],
            roots=[shows],
        ),
        None,
        None,
        access=Access(_config(tmp_path)),
        ledger=ledger,
        roots=[shows],
        trash_dir=trash,
    )
    text = service.drop_upgrade(digest[:6], user_id=7)
    assert classic.exists()
    assert retired == []
    assert "Moved old copy" not in text


def test_automatic_drop_does_not_retire_a_persisted_conflicting_replace_path(
    tmp_path, monkeypatch,
):
    shows = tmp_path / "Shows"
    classic = shows / "Doctor Who (1963)" / "Season 5" / "Doctor Who - S05E03.avi"
    classic.parent.mkdir(parents=True)
    classic.write_bytes(b"sd")
    modern = shows / "Doctor Who (2005)" / "Season 05" / "Doctor.Who.2005.S05E03.1080p.mkv"
    modern.parent.mkdir(parents=True)
    modern.write_bytes(b"hd")
    trash = tmp_path / "trash"
    trash.mkdir()
    db = tmp_path / "plex.db"
    _plex_versions(db, [
        (1, str(classic), 720, 480),
        (1, str(modern), 1920, 1080),
    ])
    digest = "c2" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(
        digest,
        Label("show", "Doctor Who", 2005, season=5, episode=3),
        replace_path=str(classic),
        replace_height=480,
    )
    ledger.mark(
        digest,
        status="imported",
        dest=str(modern.parent),
        scanned=True,
        new_paths=[str(modern)],
        upgrade_status="awaiting_plex",
    )
    retired = []

    def capture(drops, *args, **kwargs):
        retired.extend(Path(path) for path in drops)
        raise AssertionError("conflicting replacement path reached retirement")

    monkeypatch.setattr("plex_queue.importer.retire_replaced_files", capture)
    importer = Importer(
        deluge=_Deluge(),
        ledger=ledger,
        movie_dirs=[shows],
        show_dirs=[shows],
        margin=0,
        transport=None,
        plex=_Plex(),
        notify=lambda text: None,
        reachable=lambda: True,
        library=_library(
            [
                Copy(
                    "episode", "The Tomb of the Cybermen (3)", 1963, "Doctor Who",
                    5, 3, 480, str(classic),
                ),
                Copy(
                    "episode", "The Hungry Earth (1)", 2005, "Doctor Who",
                    5, 3, 1080, str(modern),
                ),
            ],
            roots=[shows],
        ),
        plex_db=db,
        min_height=1080,
        library_roots=[shows],
        trash_dir=trash,
        recycle=False,
    )
    importer.cycle(notify=False)
    assert classic.exists()
    assert retired == []


def test_finishing_season_5_does_not_remove_an_incomplete_season_6_boost_peer(tmp_path):
    ledger = Ledger(tmp_path / "imports.json")
    season5 = "d1" * 20
    season6 = "d2" * 20
    ledger.remember(season5, Label("show", "Doctor Who", 2005, season=5))
    ledger.remember(season6, Label("show", "Doctor Who", 2005, season=6))
    ledger.link_boost_members(season5, [season6])
    deluge = _Deluge([
        Torrent(season5, "Doctor.Who.2005.S05.1080p", "Seeding", 100, 0, 0),
        Torrent(season6, "Doctor.Who.2005.S06.1080p", "Downloading", 10, 0, 0),
    ])
    notes = clear_boost_siblings(ledger, deluge, season5)
    assert season6 not in deluge.removed
    assert season5 not in deluge.removed
    assert notes == [] or all("Removed" not in note for note in notes)


def test_yearless_folder_evidence_on_one_drive_does_not_authorize_another_drive(tmp_path):
    drive_a = tmp_path / "ShowsA"
    drive_b = tmp_path / "ShowsB"
    confirmed = drive_a / "Doctor Who" / "Season 05" / "Doctor.Who.2005.S05E01.mkv"
    confirmed.parent.mkdir(parents=True)
    confirmed.write_bytes(b"owned")
    unconfirmed = drive_b / "Doctor Who" / "Season 05"
    unconfirmed.mkdir(parents=True)
    digest = "e1" * 20
    download = Download(
        digest, "Doctor.Who.2005.S05E03.1080p", "/home/ttt/Downloads",
        (RemoteFile("Doctor.Who.2005.S05E03.1080p.mkv", 5),),
    )
    transport = _Transport({
        "/home/ttt/Downloads/Doctor.Who.2005.S05E03.1080p.mkv": b"hello",
    })
    library = Library(None, [drive_a, drive_b])
    library.loaded = True
    library.copies = [
        Copy(
            "episode", "The Hungry Earth (1)", 2005, "Doctor Who",
            5, 1, 1080, str(confirmed),
        ),
    ]

    def free_of(path):
        if Path(path) == drive_a:
            return 0
        return 100 * 1024 ** 3

    importer = _importer(
        tmp_path,
        _Deluge(finished=[download]),
        transport,
        [drive_a, drive_b],
        library,
        free_of=free_of,
    )
    importer.ledger.remember(
        digest, Label("show", "Doctor Who", 2005, season=5, episode=3),
    )
    importer.cycle(notify=False)
    reused = unconfirmed / "Doctor.Who.2005.S05E03.1080p.mkv"
    placed = (
        drive_b / "Doctor Who (2005)" / "Season 05" / "Doctor.Who.2005.S05E03.1080p.mkv"
    )
    assert not reused.exists()
    assert placed.read_bytes() == b"hello"


def test_yearless_folder_on_the_destination_drive_is_reused_with_confirming_copies(tmp_path):
    shows = tmp_path / "Shows"
    owned = shows / "Doctor Who" / "Season 05" / "Doctor.Who.2005.S05E01.mkv"
    owned.parent.mkdir(parents=True)
    owned.write_bytes(b"owned")
    digest = "e2" * 20
    download = Download(
        digest, "Doctor.Who.2005.S05E03.1080p", "/home/ttt/Downloads",
        (RemoteFile("Doctor.Who.2005.S05E03.1080p.mkv", 5),),
    )
    transport = _Transport({
        "/home/ttt/Downloads/Doctor.Who.2005.S05E03.1080p.mkv": b"hello",
    })
    library = Library(None, [shows])
    library.loaded = True
    library.copies = [
        Copy(
            "episode", "The Hungry Earth (1)", 2005, "Doctor Who",
            5, 1, 1080, str(owned),
        ),
    ]
    importer = _importer(
        tmp_path, _Deluge(finished=[download]), transport, [shows], library,
    )
    importer.ledger.remember(
        digest, Label("show", "Doctor Who", 2005, season=5, episode=3),
    )
    importer.cycle(notify=False)
    placed = shows / "Doctor Who" / "Season 05" / "Doctor.Who.2005.S05E03.1080p.mkv"
    assert placed.read_bytes() == b"hello"
