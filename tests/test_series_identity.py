"""Year-qualified TV identity must use the same rules in every consumer."""

from pathlib import Path

from plex_queue.boost import request_from_label_or_name, title_group_key
from plex_queue.library import Library, copy_from_file
from plex_queue.models import Copy, Hit, Torrent
from plex_queue.place import Label
from plex_queue.search import matching_hits
from plex_queue.service import Service
from plex_queue.titles import parse_request


def hit(name, seeders, info_hash):
    return Hit(name, info_hash, seeders, 1)


class _Deluge:
    def __init__(self, torrents=None):
        self.torrents = list(torrents or [])
        self.added = []

    def list_torrents(self):
        return list(self.torrents)

    def add_magnet(self, magnet):
        self.added.append(magnet)


def _library(copies=None):
    library = Library(None, [])
    library.loaded = True
    library.copies = list(copies or [])
    return library


def _search(hits):
    class Search:
        def search(self, query, match_as=None):
            return list(hits)

    return Search()


def test_classified_premiere_year_is_only_the_year_before_the_season_marker():
    from plex_queue.identity import classify_release_years

    before = classify_release_years("Doctor.Who.2005.S05E03.1080p")
    assert before.premiere == 2005
    assert before.unclassified == frozenset()

    after_pack = classify_release_years("Doctor.Who.S05.2005.1080p")
    assert after_pack.premiere is None
    assert after_pack.unclassified == frozenset({2005})

    after_episode = classify_release_years("Doctor.Who.S05E03.2005.1080p")
    assert after_episode.premiere is None
    assert after_episode.unclassified == frozenset({2005})

    both = classify_release_years("Doctor.Who.2005.S05.2010.1080p")
    assert both.premiere == 2005
    assert both.unclassified == frozenset({2010})

    yearless = classify_release_years("Doctor.Who.S05.1080p")
    assert yearless.premiere is None
    assert yearless.unclassified == frozenset()


def test_year_qualified_search_keeps_only_confirmed_series_matches():
    hits = [
        hit("Doctor.Who.2005.S05.1080p", 10, "aa" * 20),
        hit("Doctor.Who.S05.2005.1080p", 90, "bb" * 20),
        hit("Doctor.Who.S05E03.2005.1080p", 80, "cc" * 20),
        hit("Doctor.Who.S05.1963.1080p", 70, "dd" * 20),
        hit("Doctor.Who.S05.2010.1080p", 60, "ee" * 20),
        hit("Doctor.Who.1963.S05.1080p", 50, "ff" * 20),
        hit("Doctor.Who.S05.1080p", 40, "11" * 20),
        hit("Doctor.Who.2005.S05.2010.1080p", 30, "22" * 20),
    ]
    matched = matching_hits("Doctor Who (2005) season 5", hits)
    assert [item.info_hash for item in matched] == ["aa" * 20, "22" * 20]

    classic = matching_hits("Doctor Who (1963) season 5", hits)
    assert [item.info_hash for item in classic] == ["ff" * 20]


def test_being_human_broadcast_year_is_ambiguous_without_premiere_year():
    hits = [
        hit("Being.Human.2008.S03.1080p", 10, "aa" * 20),
        hit("Being.Human.S03.2011.1080p", 90, "bb" * 20),
        hit("Being.Human.2011.S03.1080p", 20, "cc" * 20),
        hit("Being.Human.S03.1080p", 80, "dd" * 20),
    ]
    uk = matching_hits("Being Human (2008) season 3", hits)
    assert [item.info_hash for item in uk] == ["aa" * 20]
    us = matching_hits("Being Human (2011) season 3", hits)
    assert [item.info_hash for item in us] == ["cc" * 20]


def test_unqualified_tv_search_keeps_existing_title_matching():
    hits = [
        hit("Doctor.Who.S05.1080p", 10, "aa" * 20),
        hit("Doctor.Who.2005.S05.1080p", 20, "bb" * 20),
        hit("Doctor.Who.1963.S05.1080p", 30, "cc" * 20),
        hit("Doctor.Who.S05.2010.1080p", 40, "dd" * 20),
    ]
    matched = matching_hits("Doctor Who season 5", hits)
    assert {item.info_hash for item in matched} == {
        "aa" * 20, "bb" * 20, "cc" * 20, "dd" * 20,
    }


def test_movie_year_search_stays_strict():
    hits = [
        hit("Alien.1080p.BluRay", 50, "aa" * 20),
        hit("Alien.1979.1080p.BluRay", 10, "bb" * 20),
        hit("Alien.1986.1080p.BluRay", 40, "cc" * 20),
    ]
    matched = matching_hits("Alien 1979", hits)
    assert [item.info_hash for item in matched] == ["bb" * 20]


def test_library_uses_folder_and_index_premiere_years_not_trailing_filename_years():
    classic = Copy(
        "episode", "An Unearthly Child", 1963, "Doctor Who",
        5, 3, 1080, "E:/Shows/Doctor Who (1963)/Season 5/S05E03.avi",
    )
    modern = Copy(
        "episode", "Victory of the Daleks", 2005, "Doctor Who",
        5, 3, 720, "E:/Shows/Doctor Who (2005)/Season 5/S05E03.avi",
    )
    trailing = Copy(
        "episode", "Victory of the Daleks", None, "Doctor Who",
        5, 3, 1080, "E:/Shows/Doctor Who/Season 5/Doctor.Who.S05E03.2005.avi",
    )
    library = _library([classic, modern, trailing])
    assert library.find(parse_request("Doctor Who (2005) s05e03")) == [modern]
    assert library.find(parse_request("Doctor Who (1963) s05e03")) == [classic]


def test_yearless_library_copy_is_ambiguous_for_a_year_qualified_request(tmp_path):
    show = tmp_path / "Breaking Bad" / "Season 5"
    show.mkdir(parents=True)
    video = show / "Breaking.Bad.S05E01.2012.1080p.mkv"
    video.write_bytes(b"x")
    copy = copy_from_file(video)
    assert copy.year is None
    library = _library([copy])
    assert library.find(parse_request("Breaking Bad (2008) s05e01")) == []
    assert library.find(parse_request("Breaking Bad s05e01")) == [copy]


def test_folder_year_corroborates_a_yearless_episode_file(tmp_path):
    show = tmp_path / "Breaking Bad (2008)" / "Season 5"
    show.mkdir(parents=True)
    video = show / "Breaking.Bad.S05E01.2012.1080p.mkv"
    video.write_bytes(b"x")
    copy = copy_from_file(video)
    assert copy.year == 2008
    library = _library([copy])
    assert library.find(parse_request("Breaking Bad (2008) s05e01")) == [copy]
    assert library.find(parse_request("Breaking Bad (2012) s05e01")) == []


def test_conflicting_folder_and_index_years_are_not_a_confirmed_match():
    copy = Copy(
        "episode", "An Unearthly Child", 2005, "Doctor Who",
        5, 3, 1080, "E:/Shows/Doctor Who (1963)/Season 5/S05E03.avi",
    )
    library = _library([copy])
    assert library.find(parse_request("Doctor Who (2005) s05e03")) == []
    assert library.find(parse_request("Doctor Who (1963) s05e03")) == []


def test_year_qualified_request_does_not_queue_an_ambiguous_release():
    library = _library()
    deluge = _Deluge()
    text = Service(library, _search([
        hit("Doctor.Who.S05.2010.1080p", 80, "aa" * 20),
        hit("Doctor.Who.S05.1080p", 70, "bb" * 20),
        hit("Doctor.Who.S05.2005.1080p", 60, "cc" * 20),
    ]), deluge).request("Doctor Who (2005) season 5", kind="show")
    assert deluge.added == []
    assert "Queued" not in text
    assert "cannot confirm" in text.lower()


def test_year_qualified_request_queues_a_confirmed_premiere_year_release():
    library = _library()
    deluge = _Deluge()
    text = Service(library, _search([
        hit("Doctor.Who.S05.2010.1080p", 80, "aa" * 20),
        hit("Doctor.Who.2005.S05.1080p", 20, "bb" * 20),
    ]), deluge).request("Doctor Who (2005) season 5", kind="show")
    assert "Queued" in text
    assert deluge.added
    assert "bb" * 20 in deluge.added[0]
    assert "aa" * 20 not in deluge.added[0]


def test_library_presence_does_not_confirm_an_ambiguous_release():
    library = _library([
        Copy(
            "episode", "An Unearthly Child", 1963, "Doctor Who",
            1, 1, 480, "E:/Shows/Doctor Who (1963)/Season 1/S01E01.avi",
        ),
    ])
    deluge = _Deluge()
    text = Service(library, _search([
        hit("Doctor.Who.S05.2005.1080p", 80, "aa" * 20),
    ]), deluge).request("Doctor Who (2005) season 5", kind="show")
    assert deluge.added == []
    assert "cannot confirm" in text.lower()


def test_deluge_does_not_treat_an_ambiguous_torrent_as_the_requested_series():
    digest = "aa" * 20
    library = _library()
    deluge = _Deluge([
        Torrent(digest, "Doctor.Who.S05.2010.1080p", "Downloading", 10, 0, 0),
    ])
    text = Service(library, _search([
        hit("Doctor.Who.2005.S05.1080p", 20, "bb" * 20),
    ]), deluge).request("Doctor Who (2005) season 5", kind="show")
    assert "Already in Deluge" not in text
    assert deluge.added == []
    assert "cannot confirm" in text.lower()


def test_deluge_ledger_year_corroborates_an_ambiguous_torrent(tmp_path):
    from plex_queue.ledger import Ledger

    digest = "aa" * 20
    library = _library()
    deluge = _Deluge([
        Torrent(digest, "Doctor.Who.S05.1080p", "Downloading", 10, 0, 0),
    ])
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(digest, Label("show", "Doctor Who", 2005, season=5))
    text = Service(library, _search([
        hit("Doctor.Who.S05.1080p", 40, digest),
    ]), deluge, ledger=ledger).request(
        "Doctor Who (2005) season 5", kind="show",
    )
    assert "Already in Deluge" in text
    assert deluge.added == []


def test_confirmed_other_series_torrent_does_not_block_the_requested_series():
    classic = "aa" * 20
    modern = "bb" * 20
    library = _library()
    deluge = _Deluge([
        Torrent(classic, "Doctor.Who.1963.S05.1080p", "Downloading", 10, 0, 0),
    ])
    text = Service(library, _search([
        hit("Doctor.Who.1963.S05.1080p", 80, classic),
        hit("Doctor.Who.2005.S05.1080p", 20, modern),
    ]), deluge).request("Doctor Who (2005) season 5", kind="show")
    assert "Already in Deluge" not in text
    assert "Queued" in text
    assert deluge.added
    assert modern in deluge.added[0]


def test_boost_and_grouping_keep_confirmed_series_years_apart():
    classic, _ = request_from_label_or_name(None, "Doctor.Who.1963.S05.1080p")
    modern, _ = request_from_label_or_name(None, "Doctor.Who.2005.S05.1080p")
    ambiguous, _ = request_from_label_or_name(None, "Doctor.Who.S05.2005.1080p")
    assert classic.year == 1963
    assert modern.year == 2005
    assert ambiguous.year is None
    classic_key = title_group_key(
        kind="show", title="Doctor Who", year=classic.year, season=5,
    )
    modern_key = title_group_key(
        kind="show", title="Doctor Who", year=modern.year, season=5,
    )
    ambiguous_key = title_group_key(
        kind="show", title="Doctor Who", year=ambiguous.year, season=5,
    )
    assert classic_key != modern_key
    assert ambiguous_key != classic_key
    assert ambiguous_key != modern_key


def test_season_fill_does_not_queue_beside_an_ambiguous_episode_torrent():
    digest = "aa" * 20
    library = _library()
    deluge = _Deluge([
        Torrent(digest, "Doctor.Who.S05E01.1080p", "Downloading", 10, 0, 0),
    ])
    text = Service(library, _search([
        hit("Doctor.Who.2005.S05E01.1080p", 40, "bb" * 20),
        hit("Doctor.Who.2005.S05E02.1080p", 30, "cc" * 20),
    ]), deluge).request("Doctor Who (2005) season 5", kind="show")
    assert "Already in Deluge" not in text
    assert "Queued" not in text
    assert deluge.added == []
    assert "cannot confirm" in text.lower()


def test_labeled_boost_keeps_the_requested_series_year():
    parsed, _ = request_from_label_or_name(
        Label("show", "Doctor Who", 2005, season=5),
        "Doctor.Who.S05.1080p",
    )
    assert parsed.year == 2005
    assert parsed.season == 5
