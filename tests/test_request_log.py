from plex_queue.request_log import RequestOutcomeLog
from plex_queue.service import FollowUp, request_outcome


def test_request_outcome_log_caps_and_filters(tmp_path):
    path = tmp_path / "request_outcomes.jsonl"
    log = RequestOutcomeLog(path, max_lines=3)
    for letter, outcome in (
        ("A", "queued"),
        ("B", "nothing"),
        ("C", "clarify"),
        ("D", "queued"),
    ):
        log.record(outcome=outcome, query=letter, title=letter, user_id=1)
    # Cap keeps the last 3 lines on disk.
    assert path.read_text(encoding="utf-8").count("\n") == 3
    rows = log.recent(limit=10)
    assert [row["query"] for row in rows] == ["D", "C", "B"]
    fails = log.recent(limit=10, failures_only=True)
    assert [row["query"] for row in fails] == ["C", "B"]
    text = log.format_recent(failures_only=True)
    assert "Recent failed requests:" in text
    assert "B" in text


def test_follow_up_outcome_bucket():
    assert request_outcome(FollowUp("Office", "Tell me a season", "season"), added=False) == (
        "need_input"
    )
