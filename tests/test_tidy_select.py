from __future__ import annotations

from plex_queue.tidy_select import (
    filter_confidence,
    parse_batch,
    parse_batch_ex,
    select_rows,
)


def test_parse_batch_kinds():
    assert parse_batch("renames 1-50") == ("rename", "1-50")
    assert parse_batch("dupes") == ("trash", "")
    assert parse_batch("abcd1234") == (None, "abcd1234")


def test_parse_batch_ex_confidence():
    assert parse_batch_ex("dupes") == ("trash", "", "plex")
    assert parse_batch_ex("weak 20") == ("trash", "20", "weak")
    assert parse_batch_ex("duplicates all") == ("trash", "all", "plex")
    assert parse_batch_ex("moves 1-20") == ("move", "1-20", None)
    assert parse_batch_ex("orphans") == ("scan", "", None)
    assert parse_batch_ex("scanabcd") == (None, "scanabcd", None)


def test_filter_confidence_plex_vs_weak():
    rows = [
        {"id": "a", "confidence": "plex"},
        {"id": "b", "confidence": "weak"},
        {"id": "c"},  # default plex
    ]
    assert [row["id"] for row in filter_confidence(rows, "plex")] == ["a", "c"]
    assert [row["id"] for row in filter_confidence(rows, "weak")] == ["b"]
    assert [row["id"] for row in filter_confidence(rows, None)] == ["a", "b", "c"]


def test_select_count_and_range():
    rows = [{"id": str(i)} for i in range(1, 11)]
    chosen, err = select_rows(rows, "3")
    assert err is None
    assert [row["id"] for row in chosen] == ["1", "2", "3"]
    chosen, err = select_rows(rows, "2-4")
    assert err is None
    assert [row["id"] for row in chosen] == ["2", "3", "4"]
    chosen, err = select_rows(rows, "1,5,10")
    assert err is None
    assert [row["id"] for row in chosen] == ["1", "5", "10"]


def test_select_season_filter():
    rows = [
        {"id": "a", "title": "Show S01E01"},
        {"id": "b", "title": "Show S02E01"},
        {"id": "c", "title": "Show S01E02"},
    ]
    chosen, err = select_rows(rows, "s01")
    assert err is None
    assert [row["id"] for row in chosen] == ["a", "c"]
    chosen, err = select_rows(rows, "s01e02")
    assert err is None
    assert [row["id"] for row in chosen] == ["c"]
