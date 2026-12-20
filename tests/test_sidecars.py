from __future__ import annotations

import os
from pathlib import Path

import pytest

from plex_queue.models import Copy
from plex_queue.sidecars import (
    inventory,
    move_exclusive,
    plan_carry,
    settle_folder,
    subtitle_tag,
)
from plex_queue.tidy import (
    _clipped_title,
    _leftover_actions,
    _title_repair_actions,
    apply_action,
    derive_buckets,
    expected_path,
)


def _write(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _move_row(source: Path, dest: Path, kind: str = "move") -> dict:
    return {
        "id": "row00001",
        "kind": kind,
        "priority": 3,
        "title": "t",
        "detail": "d",
        "source": str(source),
        "dest": str(dest),
        "status": "pending",
    }


@pytest.mark.parametrize(
    ("stem", "tag"),
    [
        ("English", "en"),
        ("SDH.eng.HI", "en.sdh"),
        ("English [SDH].eng.HI", "en.sdh"),
        ("Brazilian.por", "pt"),
        ("2_English", "en"),
        ("dan", "da"),
        ("Movie.en.forced", "en.forced"),
        ("commentary", ""),
    ],
)
def test_subtitle_tag(stem, tag):
    assert subtitle_tag(stem) == tag


@pytest.mark.parametrize(
    ("current", "proper", "clipped"),
    [
        ("Hocus Pocus (2022)", "Hocus Pocus 2 (2022)", True),
        ("Jackass (2022)", "Jackass 4.5 (2022)", True),
        ("Batman Beyond the (1999)", "Batman Beyond The Movie (1999)", True),
        ("George Carlin Years of Comedy (1997)", "George Carlin 40 Years of Comedy (1997)", True),
        ("Ace Ventura - Pet Detective (1994)", "Ace Ventura Pet Detective (1994)", False),
        ("Clerks 2 (2006)", "Clerks II (2006)", False),
        ("Some Like It Hot (1959)", "Some Like It Hot REMASTERED (1959)", False),
        ("A Nightmare on Elm Street (1984)", "A Nightmare On Elm Street 1080p BrRip x264 (1984)", False),
        ("Game Changers (2018)", "The Game Changers (2018)", False),
        ("Kill Bill Vol 1 (2003)", "Kill Bill Vol. 1 (2003)", False),
    ],
)
def test_clipped_title(current, proper, clipped):
    assert _clipped_title(current, proper) is clipped


def test_expected_path_keeps_plex_movie_title(tmp_path):
    root = tmp_path / "Kids Movies"
    for title, folder in [
        ("Batman Beyond: The Movie", "Batman Beyond The Movie (1999)"),
        ("Jackass 4.5", "Jackass 4.5 (1999)"),
        ("Guardians of the Galaxy: Vol. 2", "Guardians of the Galaxy Vol. 2 (1999)"),
    ]:
        copy = Copy("movie", title, 1999, None, None, None, 1080, str(tmp_path / "x" / "a.mp4"))
        assert expected_path(copy, root).parent.name == folder


def test_plan_carry_renames_stem_matched_and_keeps_language(tmp_path):
    old = tmp_path / "Old" / "Show - S01E02 - Title.mkv"
    sub = _write(old.parent / "Show - S01E02 - Title.eng.srt", b"a")
    other = _write(old.parent / "Show - S01E03 - Next.eng.srt", b"b")
    new = tmp_path / "New" / "Show S01E02.mkv"
    moves, dupes, left = plan_carry(old, new, [sub, other], solo=False)
    assert moves == [(sub, new.parent / "Show S01E02.eng.srt")]
    assert left == [other]
    assert dupes == []


def test_plan_carry_solo_flattens_subs_folder_and_dedupes(tmp_path):
    old = tmp_path / "Old" / "Movie.2020.1080p.mp4"
    top = _write(old.parent / "Movie.2020.1080p.srt", b"same english")
    english = _write(old.parent / "Subs" / "English.srt", b"same english")
    danish = _write(old.parent / "Subs" / "dan.srt", b"dansk")
    first = _write(old.parent / "Subs" / "2_English.srt", b"other english")
    new = tmp_path / "New" / "Movie.2020.1080p.mp4"
    moves, dupes, left = plan_carry(old, new, [top, english, danish, first], solo=True)
    targets = {source.name: dest.name for source, dest in moves}
    assert targets["English.srt"] == "Movie.2020.1080p.en.srt"
    assert targets["dan.srt"] == "Movie.2020.1080p.da.srt"
    # Second English gets a distinct name instead of overwriting.
    assert targets["2_English.srt"].startswith("Movie.2020.1080p.")
    assert targets["2_English.srt"] != "Movie.2020.1080p.en.srt"
    assert dupes == [top]
    assert left == []


@pytest.mark.parametrize("stem", ["No.Time.To.Die.2021", "It.2017", "The.Da.Vinci.Code", "Dan.in.Real.Life"])
def test_subtitle_tag_ignores_title_words(stem):
    assert subtitle_tag(stem) == ""


def test_last_episode_does_not_absorb_pack_subtitles(tmp_path):
    pack = tmp_path / "Shows" / "Show.S01.1080p"
    last = pack / "Show.S01E10.1080p.mkv"
    own = _write(pack / "Subs" / "Show.S01E10.1080p" / "2_English.srt", b"ten")
    other = _write(pack / "Subs" / "Show.S01E03.1080p" / "2_English.srt", b"three")
    loose = _write(pack / "Show.S01E04.en.srt", b"four")
    new = tmp_path / "Shows" / "Show" / "Season 01" / "Show S01E10.mkv"
    moves, _dupes, left = plan_carry(last, new, [own, other, loose], solo=True)
    assert moves == [(own, new.parent / "Show S01E10.en.srt")]
    assert set(left) == {other, loose}


def test_solo_ignores_title_language_words_and_other_sequels(tmp_path):
    old = tmp_path / "Movies" / "The Italian Job (2003)" / "The.Italian.Job.2003.1080p.mp4"
    own = _write(old.parent / "The.Italian.Job.2003.srt", b"english")
    sequel = _write(old.parent / "The.Italian.Job.2.2005.srt", b"other film")
    new = tmp_path / "Kids" / "The Italian Job (2003)" / "The.Italian.Job.2003.1080p.mp4"
    moves, _dupes, left = plan_carry(old, new, [own, sequel], solo=True)
    assert moves == [(own, new.parent / "The.Italian.Job.2003.1080p.srt")]
    assert left == [sequel]


def test_solo_rejects_absolute_episode_numbers_after_year(tmp_path):
    old = tmp_path / "Anime" / "Show (2019)" / "Show (2019) - 12 [1080p].mkv"
    other_ep = _write(old.parent / "Show (2019) - 02.eng.srt", b"two")
    part = _write(old.parent / "Subs" / "Show.Season.1.Episode.2.eng.srt", b"p2")
    new = tmp_path / "Shows" / "Show" / "Season 01" / "Show S01E12.mkv"
    moves, _dupes, left = plan_carry(old, new, [other_ep, part], solo=True)
    assert moves == []
    assert set(left) == {other_ep, part}


def test_language_title_keeps_bare_language_label(tmp_path):
    old = tmp_path / "Movies" / "The English Patient (1996)" / "The.English.Patient.1996.mkv"
    english = _write(old.parent / "Subs" / "English.srt", b"en")
    labelled = _write(old.parent / "Subs" / "Latin American.spa.srt", b"es")
    fil = _write(old.parent / "Subs" / "fil.srt", b"tl")
    new = tmp_path / "Kids" / "The English Patient (1996)" / "The.English.Patient.1996.mkv"
    moves, _dupes, left = plan_carry(old, new, [english, labelled, fil], solo=True)
    names = {source.name: dest.name for source, dest in moves}
    assert names["English.srt"] == "The.English.Patient.1996.en.srt"
    assert names["Latin American.spa.srt"] == "The.English.Patient.1996.es.srt"
    assert names["fil.srt"] == "The.English.Patient.1996.tl.srt"
    assert left == []


def test_title_ignore_keeps_trailing_label_matching_title_word(tmp_path):
    old = tmp_path / "Movies" / "The Italian Job (2003)" / "The.Italian.Job.2003.1080p.mp4"
    plain = _write(old.parent / "Subs" / "The.Italian.Job.2003.srt", b"en")
    italian = _write(old.parent / "Subs" / "The.Italian.Job.2003.Italian.srt", b"it")
    new = tmp_path / "Kids" / "The Italian Job (2003)" / "The.Italian.Job.2003.1080p.mp4"
    moves, _dupes, left = plan_carry(old, new, [plain, italian], solo=True)
    names = {source.name: dest.name for source, dest in moves}
    assert names["The.Italian.Job.2003.srt"] == "The.Italian.Job.2003.1080p.srt"
    assert names["The.Italian.Job.2003.Italian.srt"] == "The.Italian.Job.2003.1080p.it.srt"
    assert left == []


def test_release_language_tags_survive_title_ignore(tmp_path):
    old = tmp_path / "Movies" / "Film" / "Film.2019.iTA.ENG.1080p.DD5.1.H.264.mkv"
    ita = _write(old.parent / "Subs" / "ita.srt", b"it")
    eng = _write(old.parent / "Subs" / "eng.srt", b"en")
    titled = _write(old.parent / "Subs" / "Film.2019.1080p.WEB-DL.DDP5.1.H264.eng.srt", b"en2")
    new = tmp_path / "Kids" / "Film (2019)" / "Film.2019.iTA.ENG.1080p.DD5.1.H.264.mkv"
    moves, _dupes, left = plan_carry(old, new, [ita, eng, titled], solo=True)
    names = {source.name: dest.name for source, dest in moves}
    assert names["ita.srt"].endswith(".it.srt")
    assert names["eng.srt"].endswith(".en.srt")
    assert "Film.2019.1080p.WEB-DL.DDP5.1.H264.eng.srt" in names
    assert left == []


def test_longer_sibling_stem_keeps_its_subtitle(tmp_path):
    root = tmp_path / "Movies"
    cars = root / "Cars.mkv"
    cars2_sub = _write(root / "Cars.2.en.srt", b"two")
    cars_sub = _write(root / "Cars.en.srt", b"one")
    new = tmp_path / "Kids" / "Cars (2006)" / "Cars.mkv"
    moves, _dupes, left = plan_carry(
        cars, new, [cars2_sub, cars_sub], solo=False, other_stems=["Cars.2"],
    )
    assert moves == [(cars_sub, new.parent / "Cars.en.srt")]
    assert left == [cars2_sub]


def test_move_exclusive_cross_volume_keeps_existing_dest(tmp_path, monkeypatch):
    from plex_queue import sidecars

    source = _write(tmp_path / "a" / "x.srt", b"new")
    dest = _write(tmp_path / "b" / "x.srt", b"keep me")

    def no_stat(_path):
        raise OSError("forced cross-volume path")

    monkeypatch.setattr(sidecars.os, "stat", no_stat)
    with pytest.raises(FileExistsError):
        move_exclusive(source, dest)
    assert dest.read_bytes() == b"keep me"
    assert source.read_bytes() == b"new"


def test_settle_folder_never_removes_folder_holding_a_root(tmp_path):
    outer = tmp_path / "Media"
    nested_root = outer / "Sub" / "Kids"
    nested_root.mkdir(parents=True)
    _write(outer / "Sub" / "poster.jpg")
    old = outer / "Sub" / "Old Movie"
    _write(old / "fanart.jpg")
    settle_folder(old, [outer, nested_root], tmp_path / "trash", recycle=False)
    assert not old.exists()
    assert nested_root.is_dir()
    assert (outer / "Sub" / "poster.jpg").exists()


def test_settle_folder_parent_walk_is_artwork_only(tmp_path):
    shows = tmp_path / "Shows"
    show = shows / "Busy Show"
    season = show / "Season 1"
    _write(season / "thumb.jpg")
    for index in range(11):
        _write(show / f"still{index}.jpg")
    settle_folder(season, [shows], tmp_path / "trash", recycle=False)
    assert not season.exists()
    assert show.is_dir()
    other = shows / "Other Show"
    _write(other / "Season 1" / "thumb.jpg")
    _write(other / "notes.html")
    settle_folder(other / "Season 1", [shows], tmp_path / "trash", recycle=False)
    assert (other / "notes.html").exists()


def test_ledger_keeps_skip_when_move_destination_changes(tmp_path):
    from plex_queue.tidy_ledger import TidyLedger

    ledger = TidyLedger(tmp_path / "tidy.json", "secret")
    first = {
        "id": "aaaa1111", "kind": "move", "priority": 3, "title": "t", "detail": "d",
        "source": "D:\\Movies\\Film\\Film.mkv", "dest": "E:\\Kids\\Film\\Film.mkv",
        "bucket": "kids_movies", "status": "pending",
    }
    ledger.replace_pending([first])
    ledger.mark("aaaa1111", status="skipped")
    renamed = dict(first, id="bbbb2222", dest="E:\\Kids\\Film 2\\Film.mkv")
    other_bucket = dict(first, id="cccc3333", bucket="christmas")
    title_fix = dict(first, id="dddd4444", kind="rename", dest="D:\\Movies\\Film 2\\Film.mkv")
    ledger.replace_pending([renamed, other_bucket, title_fix])
    pending_ids = {row["id"] for row in ledger.pending()}
    assert pending_ids == {"cccc3333", "dddd4444"}


def test_move_exclusive_never_overwrites(tmp_path):
    source = _write(tmp_path / "a.srt", b"new")
    dest = _write(tmp_path / "b.srt", b"old")
    with pytest.raises(OSError):
        move_exclusive(source, dest)
    assert dest.read_bytes() == b"old"
    assert source.exists()


def test_apply_move_carries_subs_and_trashes_junk_folder(tmp_path):
    movies = tmp_path / "Movies"
    kids = tmp_path / "Kids Movies"
    trash = tmp_path / "trash"
    old_dir = movies / "Hocus Pocus 2 (2022) [1080p] [WEBRip] [YTS.MX]"
    source = _write(old_dir / "Hocus.Pocus.2.2022.1080p.mp4", b"video")
    _write(old_dir / "Hocus.Pocus.2.2022.1080p.srt", b"eng")
    _write(old_dir / "Subs" / "English.srt", b"eng")
    _write(old_dir / "Subs" / "cze.srt", b"cz")
    _write(old_dir / "www.YTS.MX.jpg")
    _write(old_dir / "YTSProxies.com.txt")
    kids.mkdir()
    dest = kids / "Hocus Pocus 2 (2022)" / "Hocus.Pocus.2.2022.1080p.mp4"
    message = apply_action(
        _move_row(source, dest),
        roots=[movies, kids],
        trash_dir=trash,
        recycle=False,
        free_of=lambda _path: 10 * 1024 ** 3,
    )
    names = sorted(path.name for path in dest.parent.iterdir())
    assert names == [
        "Hocus.Pocus.2.2022.1080p.cs.srt",
        "Hocus.Pocus.2.2022.1080p.en.srt",
        "Hocus.Pocus.2.2022.1080p.mp4",
    ]
    assert not old_dir.exists()
    assert (trash / old_dir.name / "www.YTS.MX.jpg").exists()
    assert movies.is_dir()
    assert "Moved 2 subtitle file(s)" in message


def test_apply_move_keeps_folder_with_unknown_files(tmp_path):
    movies = tmp_path / "Movies"
    kids = tmp_path / "Kids"
    old_dir = movies / "Sleepy Hollow [1999] 1080p"
    source = _write(old_dir / "Sleepy.Hollow.mkv", b"video")
    _write(old_dir / "Subtitles.rar", b"rar")
    _write(old_dir / "poster.jpg")
    kids.mkdir()
    dest = kids / "Sleepy Hollow (1999)" / "Sleepy.Hollow.mkv"
    message = apply_action(
        _move_row(source, dest),
        roots=[movies, kids],
        trash_dir=tmp_path / "trash",
        recycle=False,
        free_of=lambda _path: 10 * 1024 ** 3,
    )
    assert dest.exists()
    assert (old_dir / "Subtitles.rar").exists()
    assert "Old folder kept" in message


def test_apply_move_episode_only_takes_its_own_subtitle(tmp_path):
    shows = tmp_path / "Shows"
    season = shows / "Show (2019)" / "Season 2"
    source = _write(season / "Show - S02E01 - Pilot.mkv", b"v1")
    _write(season / "Show - S02E01 - Pilot.en.srt", b"s1")
    _write(season / "Show - S02E02 - Next.mkv", b"v2")
    _write(season / "Show - S02E02 - Next.en.srt", b"s2")
    dest = shows / "Show" / "Season 02" / "Show S02E01.mkv"
    apply_action(
        _move_row(source, dest),
        roots=[shows],
        trash_dir=tmp_path / "trash",
        recycle=False,
        free_of=lambda _path: 10 * 1024 ** 3,
    )
    assert (dest.parent / "Show S02E01.en.srt").read_bytes() == b"s1"
    assert (season / "Show - S02E02 - Next.en.srt").exists()
    assert (season / "Show - S02E02 - Next.mkv").exists()


def test_apply_move_from_root_never_removes_root(tmp_path):
    movies = tmp_path / "Movies"
    source = _write(movies / "Film.2020.1080p.mkv", b"v")
    _write(movies / "Film.2020.1080p.en.srt", b"s")
    _write(movies / "Unrelated.srt", b"u")
    _write(movies / "poster.jpg")
    dest = movies / "Film (2020)" / "Film.2020.1080p.mkv"
    apply_action(
        _move_row(source, dest, kind="rename"),
        roots=[movies],
        trash_dir=tmp_path / "trash",
        recycle=False,
        free_of=lambda _path: 10 * 1024 ** 3,
    )
    assert (dest.parent / "Film.2020.1080p.en.srt").exists()
    assert (movies / "Unrelated.srt").exists()
    assert (movies / "poster.jpg").exists()


def test_settle_folder_walks_up_junk_only_parents(tmp_path):
    shows = tmp_path / "Shows"
    show = shows / "Old Show"
    season = show / "Season 2"
    _write(season / "thumb.jpg")
    _write(show / "tvshow.nfo")
    notes = settle_folder(season, [shows], tmp_path / "trash", recycle=False)
    assert not season.exists()
    assert not show.exists()
    assert shows.is_dir()
    assert any("Cleaned up" in note for note in notes)


def test_settle_folder_refuses_roots_and_video(tmp_path):
    movies = tmp_path / "Movies"
    _write(movies / "poster.jpg")
    assert settle_folder(movies, [movies], None, recycle=False) == []
    assert (movies / "poster.jpg").exists()
    keep = movies / "Keep"
    _write(keep / "movie.mkv")
    _write(keep / "poster.jpg")
    settle_folder(keep, [movies], tmp_path / "trash", recycle=False)
    assert (keep / "movie.mkv").exists()


def test_inventory_treats_symlinks_as_unknown(tmp_path):
    folder = tmp_path / "Movies" / "Old"
    _write(folder / "poster.jpg")
    target = _write(tmp_path / "elsewhere" / "real.srt")
    link = folder / "linked.srt"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    inv = inventory(folder)
    assert link in inv.unknown
    notes = settle_folder(folder, [tmp_path / "Movies"], tmp_path / "trash", recycle=False)
    assert folder.exists()
    assert any("kept" in note for note in notes)


def _done(source: Path, dest: Path | None, kind: str = "move") -> dict:
    return {
        "id": f"{kind}-{source.name}",
        "kind": kind,
        "status": "done",
        "source": str(source),
        "dest": str(dest) if dest else None,
        "detail": "Misplaced in movies; move to kids_movies.",
    }


def test_leftover_audit_and_apply_backfill(tmp_path):
    movies = tmp_path / "Movies"
    kids = tmp_path / "Kids"
    old_dir = movies / "Onward (2020)"
    _write(old_dir / "Onward (2020).eng.srt", b"eng")
    _write(old_dir / "Onward (2020).nfo")
    _write(old_dir / "fanart.jpg")
    current = _write(kids / "Onward (2020)" / "Onward (2020).mkv", b"v")
    history = [_done(old_dir / "Onward (2020).mkv", current)]
    actions = _leftover_actions([], history, [movies, kids])
    assert len(actions) == 1
    row = actions[0].as_row()
    assert row["kind"] == "leftover"
    assert row["solo"] is True
    message = apply_action(
        row, roots=[movies, kids], trash_dir=tmp_path / "trash", recycle=False,
    )
    assert (current.parent / "Onward (2020).eng.srt").read_bytes() == b"eng"
    assert not old_dir.exists()
    assert "Moved 1 subtitle" in message


def test_leftover_follows_later_moves_and_blocks_unknown(tmp_path):
    movies = tmp_path / "Movies"
    kids = tmp_path / "Kids"
    old_dir = movies / "Film (2001)"
    _write(old_dir / "Film (2001).srt", b"s")
    mid = kids / "Film (2001)" / "Film (2001).mkv"
    final = _write(kids / "Film Fixed (2001)" / "Film (2001).mkv", b"v")
    history = [
        _done(old_dir / "Film (2001).mkv", mid),
        _done(mid, final, kind="rename"),
    ]
    actions = _leftover_actions([], history, [movies, kids])
    assert [tuple(pair) for pair in actions[0].pairs] == [
        (str(old_dir / "Film (2001).mkv"), str(final)),
    ]
    _write(old_dir / "theme.mp3")
    blocked = _leftover_actions([], history, [movies, kids])
    assert blocked[0].kind == "report"
    assert blocked[0].status == "blocked"


def test_leftover_finds_relocated_video_by_unique_plex_title(tmp_path):
    movies = tmp_path / "Movies"
    kids = tmp_path / "Kids"
    old_dir = movies / "Daddy Issues (2016) [YTS.MX]"
    _write(old_dir / "Subs" / "English.srt", b"s")
    moved_away = _write(kids / "Brad Williams Daddy Issues (2016)" / "renamed.mp4", b"v")
    row = _done(old_dir / "Daddy.Issues.mp4", kids / "gone" / "Daddy.Issues.mp4")
    row["title"] = "Brad Williams: Daddy Issues (2016)"
    copies = [
        Copy("movie", "Brad Williams: Daddy Issues", 2016, None, None, None, 1080, str(moved_away)),
    ]
    actions = _leftover_actions(copies, [row], [movies, kids])
    assert actions[0].kind == "leftover"
    assert actions[0].pairs[0][1] == str(moved_away)


def test_leftover_over_junk_cap_is_reported_not_proposed(tmp_path, monkeypatch):
    from plex_queue import sidecars

    movies = tmp_path / "Movies"
    kids = tmp_path / "Kids"
    old_dir = movies / "Big (2001)"
    _write(old_dir / "poster.jpg", b"x" * 64)
    current = _write(kids / "Big (2001)" / "Big (2001).mkv", b"v")
    monkeypatch.setattr(sidecars, "MAX_JUNK_TOTAL_BYTES", 10)
    actions = _leftover_actions([], [_done(old_dir / "Big (2001).mkv", current)], [movies, kids])
    assert actions[0].kind == "report"
    assert actions[0].status == "blocked"


def test_leftover_skips_folders_with_video_and_roots(tmp_path):
    movies = tmp_path / "Movies"
    kids = tmp_path / "Kids"
    pack = movies / "Pack"
    _write(pack / "Other.mkv")
    _write(pack / "poster.jpg")
    current = _write(kids / "One.mkv")
    _write(movies / "poster.jpg")
    history = [
        _done(pack / "One.mkv", current),
        _done(movies / "Loose.mkv", current),
    ]
    assert _leftover_actions([], history, [movies, kids]) == []


def test_apply_leftover_refuses_when_video_returns(tmp_path):
    movies = tmp_path / "Movies"
    old_dir = movies / "Old"
    _write(old_dir / "poster.jpg")
    row = {
        "id": "leftover1",
        "kind": "leftover",
        "source": str(old_dir),
        "pairs": [],
    }
    _write(old_dir / "back.mkv")
    with pytest.raises(OSError):
        apply_action(row, roots=[movies], trash_dir=tmp_path / "trash", recycle=False)
    assert old_dir.exists()


def test_title_repair_only_for_tidy_made_single_video_folders(tmp_path):
    kids = tmp_path / "Kids Movies"
    clipped = _write(kids / "Hocus Pocus (2022)" / "Hocus.Pocus.2.2022.mp4")
    untouched = _write(kids / "Other (2001)" / "Other.mp4")
    buckets = derive_buckets([kids])
    copies = [
        Copy("movie", "Hocus Pocus 2", 2022, None, None, None, 1080, str(clipped)),
        Copy("movie", "Other Film", 2001, None, None, None, 1080, str(untouched)),
    ]
    history = [_done(tmp_path / "Movies" / "x" / "Hocus.Pocus.2.2022.mp4", clipped)]
    actions = _title_repair_actions(copies, buckets, history)
    assert len(actions) == 1
    assert Path(actions[0].dest) == kids / "Hocus Pocus 2 (2022)" / "Hocus.Pocus.2.2022.mp4"
