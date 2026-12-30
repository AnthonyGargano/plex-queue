"""Regression coverage for the independent review of year-qualified identity."""

from pathlib import Path

from plex_queue.boost import (
    clear_boost_siblings,
    title_group_key,
    title_group_key_for_torrent,
)
from plex_queue.identity import (
    CONFLICT,
    MATCH,
    classified_premiere_year,
    release_identity,
)
from plex_queue.imdb import Identity
from plex_queue.importer import Importer
from plex_queue.ledger import Ledger
from plex_queue.library import Library
from plex_queue.models import Copy, Hit, Torrent
from plex_queue.place import Download, Label, RemoteFile
from plex_queue.service import Service
from plex_queue.titles import series_year, title_before_season


SERIES_IMDB = "tt0436992"


def hit(name, seeders, info_hash, imdb_id=None):
    return Hit(name, info_hash, seeders, 1, imdb_id)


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


def _library(copies=None):
    library = Library(None, [])
    library.loaded = True
    library.copies = list(copies or [])
    return library


def _importer(tmp_path, deluge, transport, shows, library):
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
        free_of=lambda path: 100 * 1024 ** 3,
    )


def test_legacy_ledger_year_does_not_override_a_conflicting_release_name():
    assert release_identity(
        2005, "Doctor.Who.1963.S05.1080p", ledger_year=2005,
    ) == CONFLICT
    assert release_identity(
        1963, "Doctor.Who.2005.S05.1080p", ledger_year=1963,
    ) == CONFLICT


def test_conflicting_series_torrents_with_the_same_legacy_year_are_not_removed(tmp_path):
    ledger = Ledger(tmp_path / "imports.json")
    modern = "aa" * 20
    classic = "bb" * 20
    ledger.remember(modern, Label("show", "Doctor Who", 2005, season=5))
    ledger.remember(classic, Label("show", "Doctor Who", 2005, season=5))
    ledger.link_boost_members(modern, [classic])
    ledger.mark(modern, replace_path=r"E:\Shows\Doctor Who (1963)\Season 5\S05E01.avi")
    deluge = _Deluge([
        Torrent(modern, "Doctor.Who.2005.S05.1080p", "Seeding", 100, 0, 0),
        Torrent(classic, "Doctor.Who.1963.S05.1080p", "Downloading", 10, 0, 0),
    ])
    notes = clear_boost_siblings(ledger, deluge, modern)
    assert classic not in deluge.removed
    assert modern not in deluge.removed
    assert notes == [] or all("Removed" not in note for note in notes)


def test_year_qualified_upgrade_does_not_retire_a_conflicting_legacy_replace_path(tmp_path):
    shows = tmp_path / "Shows"
    classic = shows / "Doctor Who (1963)" / "Season 5" / "Doctor Who - S05E03.avi"
    classic.parent.mkdir(parents=True)
    classic.write_bytes(b"sd")
    library = Library(None, [shows])
    library.loaded = True
    library.copies = [
        Copy(
            "episode", "The Tomb of the Cybermen (3)", 1963, "Doctor Who",
            5, 3, 480, str(classic),
        ),
    ]
    digest = "cc" * 20
    ledger = Ledger(tmp_path / "imports.json")

    class Search:
        def search(self, query, match_as=None):
            return [hit("Doctor.Who.2005.S05E03.1080p", 40, digest)]

    text = Service(
        library, Search(), _Deluge(), ledger=ledger, roots=[shows],
    ).request("Doctor Who (2005) S05E03", kind="show")
    assert "Queued" in text
    state = ledger.state(digest) or {}
    assert state.get("replace_path") != str(classic)
    assert str(classic) not in (state.get("replace_paths") or [])


def test_import_infers_a_show_year_without_crashing_on_replace(tmp_path):
    shows = tmp_path / "Shows"
    shows.mkdir()
    digest = "dd" * 20
    download = Download(
        digest, "Doctor.Who.2005.S05E03.1080p", "/home/ttt/Downloads",
        (RemoteFile("Doctor.Who.2005.S05E03.1080p.mkv", 5),),
    )
    transport = _Transport({
        "/home/ttt/Downloads/Doctor.Who.2005.S05E03.1080p.mkv": b"hello",
    })
    library = Library(None, [shows])
    library.loaded = True
    library.copies = []
    importer = _importer(
        tmp_path, _Deluge(finished=[download]), transport, [shows], library,
    )
    importer.ledger.remember(digest, Label("show", "Doctor Who", season=5, episode=3))
    notes = importer.cycle(notify=False)
    assert notes
    assert importer.ledger.label(digest).year == 2005
    assert (
        shows / "Doctor Who (2005)" / "Season 05" / "Doctor.Who.2005.S05E03.1080p.mkv"
    ).read_bytes() == b"hello"


def test_series_year_uses_the_earliest_marker_and_treats_an_empty_prefix_as_present():
    assert title_before_season("S05E03.2010.1080p") == ""
    assert title_before_season("S05.2005") == ""
    assert title_before_season("Season 5 2005") == ""
    assert series_year("S05E03.2010.1080p") is None
    assert series_year("S05.2005") is None
    assert series_year("Season 5 2005") is None
    assert classified_premiere_year("Example.Show.S05.2010.S06E01") is None
    assert series_year("Example.Show.S05.2010.S06E01") is None
    assert series_year("Doctor.Who.2005.S05.2010.1080p") == 2005
    assert title_before_season("Doctor.Who.1080p") is None


def test_sort_show_can_record_an_ambiguous_premiere_year(tmp_path):
    digest = "ee" * 20
    torrent = Torrent(digest, "Doctor.Who.S05.1080p", "Downloading", 10, 0, 0)
    importer = _importer(
        tmp_path,
        _Deluge(torrents=[torrent]),
        _Transport({}),
        [tmp_path / "Shows"],
        _library(),
    )
    text = importer._apply_label(digest[:6], "show", year=2005)
    label = importer.ledger.label(digest)
    assert label is not None
    assert label.kind == "show"
    assert label.year == 2005
    assert "2005" in text


def test_provider_confirmed_imdb_recognizes_the_same_hash_already_in_deluge(monkeypatch):
    monkeypatch.setattr(
        "plex_queue.service.suggest_identities",
        lambda text: [Identity(SERIES_IMDB, "Doctor Who", 2005, "show")],
    )
    digest = "ff" * 20
    deluge = _Deluge([
        Torrent(digest, "Doctor Who S05 The 11th Doctor Disc 1", "Downloading", 10, 0, 0),
    ])

    class Search:
        def search(self, query, match_as=None):
            return [
                hit(
                    "Doctor Who S05 The 11th Doctor Disc 1",
                    20, digest, SERIES_IMDB,
                ),
            ]

    text = Service(_library(), Search(), deluge).request(
        "Doctor Who (2005) Season 5", kind="show",
    )
    assert deluge.added == []
    assert "Already in Deluge" in text
    assert "cannot confirm" not in text.lower()


def test_unusable_primary_results_fall_back_to_the_bare_title_query():
    queries = []

    class Search:
        def search(self, query, match_as=None):
            queries.append((query, match_as))
            if query == "Doctor Who 2005 S05":
                return [
                    hit("Doctor.Who.S05.1080p", 80, "aa" * 20),
                    hit("Doctor.Who.2005.S05.COMPLETE.720p", 40, "bb" * 20),
                ]
            return [
                hit("Doctor.Who.2005.S05.1080p", 25, "cc" * 20),
            ]

    copies = [
        Copy(
            "episode", "The Hungry Earth (1)", 2005, "Doctor Who (2005)",
            5, 8, 352, "E:/Shows/Doctor Who (2005)/Season 5/S05E08.avi",
        ),
    ]
    deluge = _Deluge()
    text = Service(_library(copies), Search(), deluge, min_height=1080).request(
        "Doctor Who (2005) Season 5", kind="show",
    )
    assert ("Doctor Who 2005 S05", None) in queries
    assert ("Doctor Who", "Doctor Who 2005 S05") in queries
    assert "Queued" in text
    assert deluge.added
    assert "cc" * 20 in deluge.added[0]
    assert "bb" * 20 not in deluge.added[0]


def test_legacy_yearless_title_key_does_not_block_a_confirmed_show_boost(tmp_path):
    movies = tmp_path / "Shows"
    movies.mkdir()
    ledger = Ledger(tmp_path / "imports.json")
    stuck = "11" * 20
    alt = "22" * 20
    ledger.remember(stuck, Label("show", "Doctor Who", 2005, season=5))
    ledger.mark(stuck, title_key="show|doctor who|s05")
    torrent = Torrent(
        stuck, "Doctor.Who.S05.1080p", "Queued", 0, 0, 0, time_added=1,
    )
    assert title_group_key_for_torrent(ledger, torrent) == title_group_key(
        kind="show", title="Doctor Who", year=2005, season=5,
    )

    class Search:
        def search(self, query, match_as=None):
            return [
                hit("Doctor.Who.2005.S05.1080p", 40, stuck),
                hit("Doctor.Who.2005.S05.1080p.PROPER", 20, alt),
            ]

    deluge = _Deluge([torrent])
    text = Service(
        _library(), Search(), deluge, ledger=ledger, roots=[movies],
    ).boost_stuck(user_id=7)
    assert "Boosted 1" in text
    assert alt in "".join(deluge.added)


def test_yearless_folder_is_not_reused_without_affirmative_identity_evidence(tmp_path):
    shows = tmp_path / "Shows"
    yearless = shows / "Doctor Who" / "Season 05"
    yearless.mkdir(parents=True)
    digest = "99" * 20
    download = Download(
        digest, "Doctor.Who.2005.S05E03.1080p", "/home/ttt/Downloads",
        (RemoteFile("Doctor.Who.2005.S05E03.1080p.mkv", 5),),
    )
    transport = _Transport({
        "/home/ttt/Downloads/Doctor.Who.2005.S05E03.1080p.mkv": b"hello",
    })
    library = Library(None, [shows])
    library.loaded = True
    library.copies = []
    importer = _importer(
        tmp_path, _Deluge(finished=[download]), transport, [shows], library,
    )
    importer.ledger.remember(
        digest, Label("show", "Doctor Who", 2005, season=5, episode=3),
    )
    assert importer._allow_yearless_show_folder(
        Label("show", "Doctor Who", 2005, season=5),
        shows,
    ) is False
    importer.cycle(notify=False)
    placed = shows / "Doctor Who (2005)" / "Season 05" / "Doctor.Who.2005.S05E03.1080p.mkv"
    assert placed.read_bytes() == b"hello"
    assert not (yearless / "Doctor.Who.2005.S05E03.1080p.mkv").exists()
