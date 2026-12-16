from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from plex_queue.config import OpenSubtitlesConfig, validate_opensubtitles_config
from plex_queue.opensubtitles import SubtitleHit, movie_hash, pick_best
from plex_queue.subs import (
    SubsWorker,
    has_english_sub,
    subtitle_dest,
)


def _cfg(**overrides) -> OpenSubtitlesConfig:
    base = dict(
        api_key="test-key",
        languages=("en",),
        every_seconds=1800,
        batch_size=5,
        user_agent="plex-queue-test",
    )
    base.update(overrides)
    return OpenSubtitlesConfig(**base)


def test_validate_opensubtitles_disabled_and_missing_key():
    assert validate_opensubtitles_config(None) is None
    assert validate_opensubtitles_config({"enabled": False, "api_key": "x"}) is None
    with pytest.raises(SystemExit):
        validate_opensubtitles_config({"enabled": True})
    with pytest.raises(SystemExit):
        validate_opensubtitles_config({
            "api_key": "PUT_OPENSUBTITLES_API_KEY_HERE",
        })
    parsed = validate_opensubtitles_config({
        "api_key": "real-key",
        "every_minutes": 15,
        "batch_size": 3,
        "languages": ["en", "eng"],
    })
    assert parsed is not None
    assert parsed.every_seconds == 900
    assert parsed.batch_size == 3
    assert parsed.languages == ("en", "eng")


def test_pick_best_prefers_clean_english_over_hi():
    hits = [
        SubtitleHit(1, "en", True, False, False, 100, "hi"),
        SubtitleHit(2, "en", False, False, False, 50, "clean"),
        SubtitleHit(3, "en", False, True, False, 200, "forced"),
    ]
    best = pick_best(hits, ("en",))
    assert best is not None
    assert best.file_id == 2


def test_pick_best_falls_back_to_hi():
    hits = [
        SubtitleHit(1, "en", True, False, False, 10, "hi"),
        SubtitleHit(2, "en", True, False, True, 99, "ai"),
    ]
    best = pick_best(hits, ("en",))
    assert best is not None
    assert best.file_id == 1


def test_has_english_sidecar_variants(tmp_path):
    video = tmp_path / "Example.Story.2019.mkv"
    video.write_bytes(b"video")
    assert not has_english_sub(video, None)
    (tmp_path / "Example.Story.2019.en.srt").write_text("1\n", encoding="utf-8")
    assert has_english_sub(video, None)


def test_has_english_plain_srt(tmp_path):
    video = tmp_path / "Example.mkv"
    video.write_bytes(b"video")
    (tmp_path / "Example.srt").write_text("1\n", encoding="utf-8")
    assert has_english_sub(video, None)


def test_subtitle_dest_name():
    path = Path(r"D:\Movies\Example\Example.2019.mkv")
    assert subtitle_dest(path).name == "Example.2019.en.srt"


def test_movie_hash_too_small(tmp_path):
    path = tmp_path / "tiny.mkv"
    path.write_bytes(b"abc")
    assert movie_hash(path) is None


def test_worker_writes_en_srt(tmp_path):
    root = tmp_path / "Movies"
    root.mkdir()
    video = root / "Example.2019.mkv"
    # Large enough for moviehash path to attempt; client is mocked anyway.
    video.write_bytes(b"0" * 70000)

    class FakeClient:
        remaining_downloads = 42

        def search(self, **kwargs):
            return [SubtitleHit(9, "en", False, False, False, 1, "ok")]

        def download(self, file_id: int) -> bytes:
            assert file_id == 9
            return b"1\n00:00:01,000 --> 00:00:02,000\nHello\n"

    worker = SubsWorker(
        _cfg(batch_size=1),
        (root,),
        None,
        tmp_path / "subs_state.json",
        "x" * 16,
        client=FakeClient(),
    )
    results = worker.cycle()
    assert len(results) == 1
    assert results[0].status == "downloaded"
    assert (root / "Example.2019.en.srt").read_bytes().startswith(b"1\n")
    assert "Downloaded: 1" in worker.status_text()


def test_worker_skips_when_sidecar_exists(tmp_path):
    root = tmp_path / "Movies"
    root.mkdir()
    video = root / "Example.mkv"
    video.write_bytes(b"0" * 70000)
    (root / "Example.en.srt").write_text("already", encoding="utf-8")

    class FakeClient:
        remaining_downloads = None

        def search(self, **kwargs):
            raise AssertionError("should not search")

        def download(self, file_id: int) -> bytes:
            raise AssertionError("should not download")

    worker = SubsWorker(
        _cfg(batch_size=1),
        (root,),
        None,
        tmp_path / "subs_state.json",
        "x" * 16,
        client=FakeClient(),
    )
    results = worker.cycle()
    assert results == []


def test_worker_refuses_outside_roots(tmp_path):
    root = tmp_path / "Movies"
    root.mkdir()
    outside = tmp_path / "Outside"
    outside.mkdir()
    video = outside / "Example.mkv"
    video.write_bytes(b"0" * 70000)

    class FakeClient:
        remaining_downloads = None

        def search(self, **kwargs):
            return [SubtitleHit(1, "en", False, False, False, 1, "x")]

        def download(self, file_id: int) -> bytes:
            return b"sub"

    worker = SubsWorker(
        _cfg(),
        (root,),
        None,
        tmp_path / "subs_state.json",
        "x" * 16,
        client=FakeClient(),
    )
    result = worker.ensure_english(video)
    assert result.status == "failed"
    assert "outside" in result.detail.lower()
    assert not (outside / "Example.en.srt").exists()


def test_worker_refuses_symlink_dest(tmp_path):
    root = tmp_path / "Movies"
    root.mkdir()
    video = root / "Example.mkv"
    video.write_bytes(b"0" * 70000)
    outside = tmp_path / "secret.srt"
    outside.write_text("secret", encoding="utf-8")
    dest = root / "Example.en.srt"
    try:
        dest.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks not available")

    class FakeClient:
        remaining_downloads = None

        def search(self, **kwargs):
            return [SubtitleHit(1, "en", False, False, False, 1, "x")]

        def download(self, file_id: int) -> bytes:
            return b"1\nnew\n"

    worker = SubsWorker(
        _cfg(),
        (root,),
        None,
        tmp_path / "subs_state.json",
        "x" * 16,
        client=FakeClient(),
    )
    result = worker.ensure_english(video)
    assert result.status == "failed"
    assert outside.read_text(encoding="utf-8") == "secret"


def test_plex_embedded_english_skips(tmp_path):
    root = tmp_path / "Movies"
    root.mkdir()
    video = root / "Example.mkv"
    video.write_bytes(b"video")
    db = tmp_path / "plex.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE media_parts (id INTEGER PRIMARY KEY, file TEXT);
        CREATE TABLE media_streams (
            id INTEGER PRIMARY KEY,
            media_part_id INTEGER,
            stream_type INTEGER,
            language TEXT,
            language_code TEXT
        );
        """
    )
    conn.execute("INSERT INTO media_parts(id, file) VALUES (1, ?)", (str(video),))
    conn.execute(
        "INSERT INTO media_streams(id, media_part_id, stream_type, language, language_code) "
        "VALUES (1, 1, 3, 'English', 'eng')"
    )
    conn.commit()
    conn.close()
    assert has_english_sub(video, db)


def test_plex_embedded_english_ietf_tag(tmp_path):
    root = tmp_path / "Movies"
    root.mkdir()
    video = root / "Example2.mkv"
    video.write_bytes(b"video")
    db = tmp_path / "plex.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE media_parts (id INTEGER PRIMARY KEY, file TEXT);
        CREATE TABLE media_streams (
            id INTEGER PRIMARY KEY,
            media_part_id INTEGER,
            stream_type INTEGER,
            language TEXT,
            language_code TEXT
        );
        """
    )
    conn.execute("INSERT INTO media_parts(id, file) VALUES (1, ?)", (str(video),))
    conn.execute(
        "INSERT INTO media_streams(id, media_part_id, stream_type, language, language_code) "
        "VALUES (1, 1, 3, '', 'en-US')"
    )
    conn.commit()
    conn.close()
    assert has_english_sub(video, db)


def test_unreadable_plex_db_does_not_treat_video_as_missing_english(tmp_path):
    root = tmp_path / "Movies"
    root.mkdir()
    video = root / "Example.mkv"
    video.write_bytes(b"video")
    db = tmp_path / "plex.db"
    db.write_bytes(b"not a sqlite database")
    # Fail closed: a busy/unreadable Plex DB must not spend OpenSubtitles quota.
    assert has_english_sub(video, db)


def test_priority_batch_does_not_jump_library_cursor(tmp_path):
    root = tmp_path / "Movies"
    root.mkdir()
    older = root / "AAA.mkv"
    newer = root / "ZZZ.mkv"
    older.write_bytes(b"0" * 70000)
    newer.write_bytes(b"0" * 70000)

    class FakeClient:
        remaining_downloads = None

        def search(self, **kwargs):
            return [SubtitleHit(1, "en", False, False, False, 1, "x")]

        def download(self, file_id: int) -> bytes:
            return b"1\nok\n"

    worker = SubsWorker(
        _cfg(batch_size=1),
        (root,),
        None,
        tmp_path / "subs_state.json",
        "x" * 16,
        client=FakeClient(),
    )
    from plex_queue.upgrades import path_key

    worker._state["cursor"] = path_key(older)
    worker._priority = [path_key(newer)]
    worker.cycle()
    assert worker._state.get("cursor") == path_key(older)


def test_quota_keeps_unprocessed_priority(tmp_path):
    root = tmp_path / "Movies"
    root.mkdir()
    first = root / "Alpha.mkv"
    second = root / "Beta.mkv"
    first.write_bytes(b"0" * 70000)
    second.write_bytes(b"0" * 70000)

    class FakeClient:
        remaining_downloads = None

        def search(self, **kwargs):
            return [SubtitleHit(1, "en", False, False, False, 1, "x")]

        def download(self, file_id: int) -> bytes:
            from plex_queue.opensubtitles import OpenSubtitlesError

            raise OpenSubtitlesError("OpenSubtitles rate limit hit; try again later.")

    worker = SubsWorker(
        _cfg(batch_size=2),
        (root,),
        None,
        tmp_path / "subs_state.json",
        "x" * 16,
        client=FakeClient(),
    )
    from plex_queue.upgrades import path_key

    worker._priority = [path_key(first), path_key(second)]
    results = worker.cycle()
    assert results and results[0].status == "failed"
    assert path_key(first) in worker._priority
    assert path_key(second) in worker._priority
    assert path_key(first) not in (worker._state.get("failed") or {})


def test_retryable_priority_title_stays_hot(tmp_path):
    root = tmp_path / "Movies"
    root.mkdir()
    first = root / "Alpha.mkv"
    second = root / "Beta.mkv"
    first.write_bytes(b"0" * 70000)
    second.write_bytes(b"0" * 70000)
    calls = {"n": 0}

    class FakeClient:
        remaining_downloads = None

        def search(self, **kwargs):
            return [SubtitleHit(1, "en", False, False, False, 1, "x")]

        def download(self, file_id: int) -> bytes:
            calls["n"] += 1
            if calls["n"] == 1:
                from plex_queue.opensubtitles import OpenSubtitlesError

                raise OpenSubtitlesError("OpenSubtitles file download failed (503).")
            return b"1\nok\n"

    worker = SubsWorker(
        _cfg(batch_size=2),
        (root,),
        None,
        tmp_path / "subs_state.json",
        "x" * 16,
        client=FakeClient(),
    )
    from plex_queue.upgrades import path_key

    worker._priority = [path_key(first), path_key(second)]
    results = worker.cycle()
    assert [item.status for item in results] == ["failed", "downloaded"]
    assert path_key(first) not in (worker._state.get("failed") or {})
    assert path_key(first) in worker._priority
    assert path_key(second) not in worker._priority


def test_cdn_404_is_hard_failure(tmp_path):
    root = tmp_path / "Movies"
    root.mkdir()
    video = root / "Example.mkv"
    video.write_bytes(b"0" * 70000)

    class FakeClient:
        remaining_downloads = None

        def search(self, **kwargs):
            return [SubtitleHit(1, "en", False, False, False, 1, "x")]

        def download(self, file_id: int) -> bytes:
            from plex_queue.opensubtitles import OpenSubtitlesError

            raise OpenSubtitlesError("OpenSubtitles file download failed (404).")

    worker = SubsWorker(
        _cfg(batch_size=1),
        (root,),
        None,
        tmp_path / "subs_state.json",
        "x" * 16,
        client=FakeClient(),
    )
    results = worker.cycle()
    assert results and results[0].status == "failed"
    assert results[0].path in (worker._state.get("failed") or {})


def test_queue_after_import_prioritizes(tmp_path):
    root = tmp_path / "Movies"
    root.mkdir()
    first = root / "Alpha.mkv"
    second = root / "Beta.mkv"
    first.write_bytes(b"0" * 70000)
    second.write_bytes(b"0" * 70000)
    downloaded: list[str] = []

    class FakeClient:
        remaining_downloads = None

        def search(self, **kwargs):
            return [SubtitleHit(1, "en", False, False, False, 1, "x")]

        def download(self, file_id: int) -> bytes:
            return b"1\nok\n"

    worker = SubsWorker(
        _cfg(batch_size=1),
        (root,),
        None,
        tmp_path / "subs_state.json",
        "x" * 16,
        client=FakeClient(),
    )

    def track_ensure(path: Path):
        downloaded.append(path.name)
        dest = subtitle_dest(path)
        dest.write_bytes(b"1\nok\n")
        from plex_queue.subs import SubsResult
        from plex_queue.upgrades import path_key

        return SubsResult("downloaded", "ok", path_key(path))

    worker.ensure_english = track_ensure  # type: ignore[method-assign]
    worker.queue_after_import([second])
    assert downloaded
    assert downloaded[0].casefold() == "beta.mkv"
