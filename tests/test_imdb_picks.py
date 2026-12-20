from plex_queue.bot import _pick_index
from plex_queue.imdb import Identity, format_title_picks, suggest_identities
from plex_queue.service import TitlePick, _from_identity, _need_show_season, request_outcome


def test_suggest_identities_ranks_exact_newer_and_caps():
    rows = [
        {"id": "tt0001", "l": "Office Party", "qid": "movie", "y": 2010},
        {"id": "tt0002", "l": "The Office", "qid": "tvSeries", "y": 2005},
        {"id": "tt0003", "l": "The Office", "qid": "movie", "y": 2010},
        {"id": "tt0004", "l": "The Office", "qid": "movie", "y": 2005},
        {"id": "tt0005", "l": "Star Wars The Force Awakens", "qid": "movie", "y": 2015},
        {"id": "tt0006", "l": "The Office", "qid": "tvSeries", "y": 1995},
        {"id": "tt0007", "l": "The Force Awakens", "qid": "movie", "y": 2015},
        {"id": "tt0002", "l": "The Office Dup", "qid": "tvSeries", "y": 2005},
    ]
    picks = suggest_identities("the office", rows=rows, limit=5)
    # Single-token "office" only matches titles that are exactly that word.
    assert [item.imdb_id for item in picks] == [
        "tt0003",  # exact movie 2010
        "tt0002",  # exact show 2005 (title ties; lower id first among equals)
        "tt0004",  # exact movie 2005
        "tt0006",  # exact show 1995
    ]
    multi = suggest_identities("force awakens", rows=rows, limit=5)
    assert [item.imdb_id for item in multi] == ["tt0007", "tt0005"]
    assert len(suggest_identities("the office", rows=rows, limit=2)) == 2


def test_suggest_identities_respects_year_and_needs_imdb_id():
    rows = [
        {"id": "tt1", "l": "Dune", "qid": "movie", "y": 2021},
        {"id": "tt2", "l": "Dune", "qid": "movie", "y": 1984},
        {"l": "Dune", "qid": "movie", "y": 1984},  # no id → skipped
    ]
    picks = suggest_identities("dune 1984", rows=rows, limit=5)
    assert [item.imdb_id for item in picks] == ["tt2"]


def test_format_title_picks_and_reply_index():
    options = (
        Identity("tt1", "The Office", 2005, "show"),
        Identity("tt2", "The Office", 2010, "movie"),
    )
    text = format_title_picks(options)
    assert text.startswith("Which did you mean? Reply with 1-2:")
    assert "1. The Office (2005) — TV show" in text
    assert "2. The Office (2010) — movie" in text
    assert _pick_index("1", 2) == 0
    assert _pick_index("2", 2) == 1
    assert _pick_index("3", 2) is None
    assert _pick_index("S01", 2) is None
    pick = TitlePick("the office", text, options)
    assert request_outcome(pick, added=False) == "clarify"


def test_from_identity_keeps_season_on_imdb_follow_up():
    identity = Identity("tt0386676", "The Office", 2005, "show")
    parsed = _from_identity("https://www.imdb.com/title/tt0386676/ S01", identity)
    assert parsed.imdb_id == "tt0386676"
    assert parsed.kind == "show"
    assert parsed.season == 1
    assert parsed.tokens == ("office",)
    assert parsed.collection is False

    whole = _from_identity(
        "https://www.imdb.com/title/tt0386676/ tv show", identity,
    )
    assert whole.imdb_id == "tt0386676"
    assert whole.kind == "show"
    assert whole.collection is True
    assert whole.season is None
    assert whole.franchise == "The Office"


def test_need_show_season_keeps_imdb_continue_url():
    follow = _need_show_season(
        "The Office",
        [],
        continue_as="https://www.imdb.com/title/tt0386676/",
    )
    assert follow.mode == "season"
    assert follow.query == "https://www.imdb.com/title/tt0386676/"
    assert "The Office" in follow.text
