"""Acceptance fixtures for year-qualified television acquisition."""

from plex_queue.boost import (
    clear_boost_siblings,
    title_group_key,
    title_key_is_precise,
)
from plex_queue.identity import (
    AMBIGUOUS,
    CONFLICT,
    MATCH,
    MISMATCH,
    normalize_imdb_id,
    release_identity,
)
from plex_queue.imdb import Identity
from plex_queue.ledger import Ledger
from plex_queue.library import Library
from plex_queue.models import Copy, Hit, Torrent
from plex_queue.place import Label
from plex_queue.search import dedupe_hits, matching_hits
from plex_queue.service import Service
from plex_queue.titles import parse_request


SERIES_IMDB = "tt0436992"
CLASSIC_IMDB = "tt0056751"
EPISODE_IMDB = "tt1628033"


def hit(name, seeders, info_hash, imdb_id=None):
    return Hit(name, info_hash, seeders, 1, imdb_id)


class _Deluge:
    def __init__(self, torrents=None):
        self.torrents = list(torrents or [])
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


def _library(copies=None):
    library = Library(None, [])
    library.loaded = True
    library.copies = list(copies or [])
    return library


def _live_library():
    """Sanitized live state: 2005 S5 has only E08-E13 at 352p; 1963 S5 exists."""
    copies = [
        Copy(
            "episode", "The Tomb of the Cybermen (1)", 1963, "Doctor Who",
            5, 1, 480, "E:/Shows/Doctor Who (1963)/Season 5/S05E01.avi",
        ),
    ]
    for episode, title in (
        (8, "The Hungry Earth (1)"),
        (9, "Cold Blood (2)"),
        (10, "Vincent and the Doctor"),
        (11, "The Lodger"),
        (12, "The Pandorica Opens (1)"),
        (13, "The Big Bang (2)"),
    ):
        copies.append(
            Copy(
                "episode", title, 2005, "Doctor Who (2005)",
                5, episode, 352,
                f"E:/Shows/Doctor Who (2005)/Season 5/S05E{episode:02d}.avi",
            )
        )
    return _library(copies)


def test_year_qualified_search_sends_title_year_and_season_to_the_provider():
    queries = []

    class Search:
        def search(self, query, match_as=None):
            queries.append((query, match_as))
            if query == "Doctor Who 2005 S05":
                return [
                    hit(
                        "Doctor Who 2005 S05-6 S05-S06 1080p BluRay x264-MULTI",
                        25, "aa" * 20,
                    ),
                    hit(
                        "Doctor.Who.2005.S05.COMPLETE.720p.BluRay.x264-GalaxyTV",
                        128, "bb" * 20,
                    ),
                ]
            return [
                hit(
                    "Doctor.Who.2005.S05.COMPLETE.720p.BluRay.x264-GalaxyTV",
                    128, "bb" * 20,
                ),
            ]

    deluge = _Deluge()
    text = Service(_live_library(), Search(), deluge).request(
        "Doctor Who (2005) Season 5", kind="show",
    )
    assert queries[0] == ("Doctor Who 2005 S05", None)
    assert all(query != "Doctor Who" for query, _match in queries)
    assert "Queued" in text
    assert deluge.added
    assert "aa" * 20 in deluge.added[0]
    assert "bb" * 20 not in deluge.added[0]


def test_year_qualified_episode_search_sends_year_season_and_episode():
    queries = []

    class Search:
        def search(self, query, match_as=None):
            queries.append((query, match_as))
            return [hit("Doctor.Who.2005.S05E01.1080p", 20, "aa" * 20)]

    deluge = _Deluge()
    text = Service(_library(), Search(), deluge).request(
        "Doctor Who (2005) S05E01", kind="show",
    )
    assert queries[0][0] == "Doctor Who 2005 S05E01"
    assert "Queued" in text
    assert deluge.added


def test_dedupe_hits_keeps_the_first_copy_of_each_info_hash():
    first = hit("Doctor.Who.2005.S05.1080p", 10, "aa" * 20)
    duplicate = hit("Doctor.Who.2005.S05.720p", 90, "aa" * 20)
    other = hit("Doctor.Who.2005.S05.1080p.PROPER", 5, "bb" * 20)
    assert [item.seeders for item in dedupe_hits([first, duplicate, other])] == [10, 5]


def test_year_qualified_search_falls_back_when_the_specific_query_is_empty():
    queries = []

    class Search:
        def search(self, query, match_as=None):
            queries.append((query, match_as))
            if query == "Doctor Who 2005 S05":
                return []
            return [
                hit("Doctor.Who.2005.S05.1080p", 40, "cc" * 20),
            ]

    deluge = _Deluge()
    text = Service(_library(), Search(), deluge).request(
        "Doctor Who (2005) Season 5", kind="show",
    )
    assert queries == [
        ("Doctor Who 2005 S05", None),
        ("Doctor Who", "Doctor Who 2005 S05"),
    ]
    assert "Queued" in text
    assert "cc" * 20 in deluge.added[0]


def test_missing_episodes_are_eligible_when_a_confirmed_1080p_pack_exists():
    library = _live_library()
    found = library.find(parse_request("Doctor Who (2005) Season 5"))
    assert sorted(copy.episode for copy in found) == [8, 9, 10, 11, 12, 13]
    classic = library.find(parse_request("Doctor Who (1963) Season 5"))
    assert [copy.episode for copy in classic] == [1]

    class Search:
        def search(self, query, match_as=None):
            return [
                hit(
                    "Doctor Who 2005 S05-6 S05-S06 1080p BluRay x264-MULTI",
                    25, "aa" * 20,
                ),
            ]

    deluge = _Deluge()
    text = Service(library, Search(), deluge).request(
        "Doctor Who (2005) Season 5", kind="show",
    )
    assert "Queued" in text
    assert deluge.added


def test_below_min_height_pack_does_not_fill_missing_episodes_when_a_weak_copy_exists():
    class Search:
        def search(self, query, match_as=None):
            return [
                hit(
                    "Doctor.Who.2005.S05.COMPLETE.720p.BluRay.x264-GalaxyTV",
                    128, "bb" * 20,
                ),
            ]

    deluge = _Deluge()
    text = Service(_live_library(), Search(), deluge).request(
        "Doctor Who (2005) Season 5", kind="show",
    )
    assert deluge.added == []
    assert "1080p" in text
    assert "Queued" not in text


def test_matching_series_imdb_confirms_an_ambiguous_release(monkeypatch):
    monkeypatch.setattr(
        "plex_queue.service.suggest_identities",
        lambda text: [Identity(SERIES_IMDB, "Doctor Who", 2005, "show")],
    )

    class Search:
        def search(self, query, match_as=None):
            return [
                hit("Doctor Who S05 The 11th Doctor Disc 1", 20, "dd" * 20, SERIES_IMDB),
            ]

    deluge = _Deluge()
    text = Service(_library(), Search(), deluge).request(
        "Doctor Who (2005) Season 5", kind="show",
    )
    assert "Queued" in text
    assert "dd" * 20 in deluge.added[0]


def test_conflicting_series_imdb_does_not_override_a_different_premiere_year():
    assert release_identity(
        2005, "Doctor.Who.1963.S05.1080p",
        provider_imdb=SERIES_IMDB, request_imdb=SERIES_IMDB,
    ) == CONFLICT
    hits = [
        hit("Doctor.Who.1963.S05.1080p", 40, "ee" * 20, SERIES_IMDB),
        hit("Doctor.Who.2005.S05.1080p", 10, "ff" * 20, SERIES_IMDB),
    ]
    matched = matching_hits("Doctor Who (2005) season 5", hits)
    assert [item.info_hash for item in matched] == ["ff" * 20]


def test_missing_malformed_and_episode_level_imdb_ids_do_not_confirm_identity():
    assert normalize_imdb_id(None) == (None, "missing")
    assert normalize_imdb_id("not-an-id") == (None, "malformed")
    assert normalize_imdb_id("0436992") == (SERIES_IMDB, "present")
    assert release_identity(
        2005, "Doctor Who S05E01 The Eleventh Hour",
        provider_imdb=None, request_imdb=SERIES_IMDB,
    ) == AMBIGUOUS
    assert release_identity(
        2005, "Doctor Who S05E01 The Eleventh Hour",
        provider_imdb="bad", request_imdb=SERIES_IMDB,
    ) == AMBIGUOUS
    assert release_identity(
        2005, "Doctor Who S05E01 The Eleventh Hour",
        provider_imdb=EPISODE_IMDB, request_imdb=SERIES_IMDB,
    ) == AMBIGUOUS
    assert release_identity(
        2005, "Doctor.Who.2005.S05E01.1080p",
        provider_imdb=EPISODE_IMDB, request_imdb=SERIES_IMDB,
    ) == MATCH
    assert release_identity(
        2005, "Doctor.Who.1963.S05.1080p",
        provider_imdb=CLASSIC_IMDB, request_imdb=SERIES_IMDB,
    ) == MISMATCH


def test_ambiguous_deluge_block_is_actionable_and_does_not_queue():
    digest = "aa" * 20
    deluge = _Deluge([
        Torrent(digest, "Doctor.Who.S05.1080p", "Downloading", 10, 0, 0),
    ])

    class Search:
        def search(self, query, match_as=None):
            return [hit("Doctor.Who.2005.S05.1080p", 20, "bb" * 20)]

    text = Service(_library(), Search(), deluge).request(
        "Doctor Who (2005) Season 5", kind="show",
    )
    assert deluge.added == []
    assert "Already in Deluge" not in text
    assert "cannot confirm" in text.lower()
    assert "did not start another download" in text.lower()
    assert "aa" * 3 in text.lower() or digest[:6] in text
    assert "/sort" in text
    assert "/rm" in text
    assert deluge.removed == []


def test_yearless_show_keys_are_not_precise_enough_for_cleanup():
    yearless = title_group_key(kind="show", title="Doctor Who", season=5)
    confirmed = title_group_key(
        kind="show", title="Doctor Who", year=2005, season=5,
    )
    assert yearless == "show|doctor who|s05"
    assert title_key_is_precise(yearless) is False
    assert title_key_is_precise(confirmed) is True


def test_finishing_one_series_cannot_remove_an_unrelated_same_title_torrent(tmp_path):
    ledger = Ledger(tmp_path / "imports.json")
    modern = "aa" * 20
    classic = "bb" * 20
    unlabeled = "cc" * 20
    ledger.remember(modern, Label("show", "Doctor Who", 2005, season=5))
    ledger.remember(classic, Label("show", "Doctor Who", 1963, season=5))
    ledger.link_boost_members(modern, [classic, unlabeled])
    deluge = _Deluge([
        Torrent(modern, "Doctor.Who.2005.S05.1080p", "Seeding", 100, 0, 0),
        Torrent(classic, "Doctor.Who.1963.S05.1080p", "Downloading", 10, 0, 0),
        Torrent(unlabeled, "Doctor.Who.S05.1080p", "Downloading", 0, 0, 0),
    ])
    notes = clear_boost_siblings(ledger, deluge, modern)
    assert classic not in deluge.removed
    assert unlabeled not in deluge.removed
    assert modern not in deluge.removed
    assert notes == [] or all("Removed" not in note for note in notes)


def test_unqualified_tv_and_movie_search_stay_unchanged():
    tv_hits = [
        hit("Doctor.Who.S05.1080p", 10, "aa" * 20),
        hit("Doctor.Who.2005.S05.1080p", 20, "bb" * 20),
        hit("Doctor.Who.1963.S05.1080p", 30, "cc" * 20),
    ]
    matched = matching_hits("Doctor Who season 5", tv_hits)
    assert {item.info_hash for item in matched} == {
        "aa" * 20, "bb" * 20, "cc" * 20,
    }
    movie_hits = [
        hit("Alien.1080p.BluRay", 50, "dd" * 20),
        hit("Alien.1979.1080p.BluRay", 10, "ee" * 20),
        hit("Alien.1986.1080p.BluRay", 40, "ff" * 20),
    ]
    movies = matching_hits("Alien 1979", movie_hits)
    assert [item.info_hash for item in movies] == ["ee" * 20]
