from plex_queue.models import Hit
from plex_queue.place import cleaned_title, is_sample_or_trailer
from plex_queue.search import matching_hits
from plex_queue.titles import (
    combine_follow_up,
    franchise_match,
    is_junk_release,
    parse_request,
    phrase_match,
    screen_height,
    title_after_season,
    title_before_season,
    tokenize,
    video_height,
)


def test_height_from_release_name():
    assert video_height("Movie.Name.2019.1080p.BluRay.x264") == 1080
    assert video_height("Movie.Name.2160p.UHD") == 2160
    assert video_height("Movie.Name.4K.HDR") == 2160
    assert video_height("Movie.Name.720p.WEBRip") == 720
    assert video_height("Movie Name") is None


def test_title_before_season_strips_episode_name():
    assert title_before_season("I Spy - S03E05 - Philotimo") == "I Spy"
    assert title_before_season("I Spy - S01E01 - So Long, Patrick Henry") == "I Spy"
    assert title_before_season("Thomas the Tank Engine & Friends S02E10") == (
        "Thomas the Tank Engine & Friends"
    )
    assert title_before_season("Show.Name.1x02.Episode.Title") == "Show Name"
    assert title_before_season("Plain Movie Name 2020") is None
    assert title_after_season("I Spy - S03E05 - Philotimo") == "Philotimo"
    assert title_after_season("Show S01E02") is None
    from plex_queue.titles import is_release_only_label

    assert is_release_only_label("1080p")
    assert is_release_only_label("Complete Series")
    assert is_release_only_label("The Complete Series")
    assert is_release_only_label("Full Season")
    assert not is_release_only_label("Episodes")
    assert not is_release_only_label("I Spy")
    assert not is_release_only_label("Breaking Bad")


def test_query_drops_articles_year_and_episode_code():
    request = parse_request("The Example Story 2019 S02E05")
    assert request.tokens == ("example", "story")
    assert request.year == 2019
    assert request.season == 2
    assert request.episode == 5


def test_imdb_link_is_kept_and_removed_from_the_title_words():
    request = parse_request("https://www.imdb.com/title/tt0133093/?ref_=nv_sr")
    assert request.imdb_id == "tt0133093"
    assert request.tokens == ()
    assert request.kind is None


def test_a_leading_kind_word_is_not_part_of_the_title():
    movie = parse_request("movie Inception")
    assert movie.kind == "movie"
    assert movie.tokens == ("inception",)
    assert movie.collection is False


def test_tv_show_without_a_season_fills_the_series():
    show = parse_request("rocco's modern life tv show")
    assert show.kind == "show"
    assert show.collection is True
    truman = parse_request("The Truman Show tv show")
    assert truman.kind == "movie"
    assert truman.collection is False
    assert truman.tokens == ("truman", "show")
    truman_pack = parse_request("The Truman Show all tv shows")
    assert truman_pack.kind == "movie"
    assert truman_pack.collection is False
    watch_truman = parse_request("watch the truman show all tv shows")
    assert watch_truman.kind == "movie"
    assert watch_truman.collection is False
    assert watch_truman.tokens == ("truman", "show")
    assert parse_request("The Truman Show tv show all tv shows").kind == "movie"
    assert tokenize("rocko\u2019s modern life") == ["rocko", "modern", "life"]
    assert tokenize("can\u2019t") == ["cant"]
    assert show.collection is True
    assert show.season is None
    assert show.tokens == ("rocco", "modern", "life")
    assert show.franchise == "rocco's modern life"
    assert parse_request("tv show Breaking Bad").collection is True
    assert parse_request("Breaking Bad S01").collection is False
    assert parse_request("Breaking Bad S01").season == 1
    office = parse_request("show The Office")
    assert office.kind == "show"
    assert office.collection is True
    assert office.tokens == ("office",)


def test_a_title_that_ends_in_show_is_not_classified():
    # Known film "The Truman Show" is forced to movie; other *Show titles stay unclear.
    request = parse_request("The Truman Show")
    assert request.kind == "movie"
    assert request.collection is False
    assert request.tokens == ("truman", "show")
    late = parse_request("The Late Show")
    assert late.kind is None
    assert late.tokens == ("late", "show")


def test_an_episode_code_means_a_show_unless_they_also_said_movie():
    assert parse_request("The Office S02E05").kind == "show"
    assert parse_request("movie The Office S02E05").kind is None


def test_a_bare_season_code_is_a_show_season():
    request = parse_request("Example Show S01")
    assert request.kind == "show"
    assert request.season == 1
    assert request.episode is None
    assert request.tokens == ("example", "show")


def test_episode_without_a_season_is_incomplete():
    request = parse_request("Example Show episode 3")
    assert request.season is None
    assert request.episode is None
    assert request.tokens == ("example", "show")


def test_kind_word_is_only_the_whole_reply():
    from plex_queue.titles import kind_word

    assert kind_word("movie") == "movie"
    assert kind_word("TV show") == "show"
    assert kind_word("movie Inception") is None


def test_widescreen_1080p_is_not_judged_by_the_short_side():
    assert screen_height(1920, 796) == 1080
    assert screen_height(1920, 800) == 1080
    assert screen_height(3840, 1600) == 2160
    assert screen_height(1280, 720) == 720
    assert screen_height(720, 480) == 480
    assert screen_height(None, 796) == 796


def test_probe_height_uses_width_for_widescreen(monkeypatch, tmp_path):
    from plex_queue import library as library_mod

    video = tmp_path / "wide.mkv"
    video.write_bytes(b"x")

    class Completed:
        stdout = "1920,800\n"
        returncode = 0

    monkeypatch.setattr(library_mod.shutil, "which", lambda name: "ffprobe")
    monkeypatch.setattr(
        library_mod.subprocess,
        "run",
        lambda *args, **kwargs: Completed(),
    )
    assert library_mod.probe_height(str(video)) == 1080


def test_a_trilogy_is_a_movie_set_named_by_its_first_word():
    request = parse_request("matrix trilogy")
    assert request.collection is True
    assert request.kind == "movie"
    assert request.tokens == ("matrix",)
    assert request.franchise == "matrix"
    assert request.collection_limit == 3
    assert franchise_match(request.tokens, tokenize("The Matrix Reloaded"))
    assert not phrase_match(("matrix",), tokenize("The Matrix Reloaded"))


def test_all_of_the_movies_names_the_franchise():
    clerks = parse_request("all of the clerks movies")
    assert clerks.collection is True
    assert clerks.kind == "movie"
    assert clerks.franchise == "clerks"
    assert clerks.collection_limit is None
    stories = parse_request("all of the toy stories")
    assert stories.franchise == "toy story"
    assert stories.tokens == ("toy", "story")
    assert parse_request("all of me").collection is False


def test_all_of_a_tv_show_is_a_show_season_set():
    office = parse_request("All of the office tv show")
    assert office.collection is True
    assert office.kind == "show"
    assert office.franchise == "office"
    assert office.tokens == ("office",)
    # No "the" after "of" must not leave a leading "of" in the title.
    lasso = parse_request("All of ted lasso tv show")
    assert lasso.kind == "show"
    assert lasso.franchise == "ted lasso"
    assert lasso.tokens == ("ted", "lasso")
    seasons = parse_request("all seasons of The Office")
    assert seasons.collection is True
    assert seasons.kind == "show"
    assert seasons.tokens == ("office",)
    series = parse_request("all the office series")
    assert series.kind == "show"
    assert series.franchise == "office"
    # Bare "all of X" is a set, but movie vs show stays unclear.
    bare = parse_request("all of ted lasso")
    assert bare.collection is True
    assert bare.kind is None
    assert bare.franchise == "ted lasso"
    # Single-word "all of me" (with or without a kind word) is the film title, not a set.
    assert parse_request("all of me movie").collection is False
    assert parse_request("all of me tv show").collection is False
    assert parse_request("all of me").collection is False
    watch_me = parse_request("watch all of me tv show")
    assert watch_me.collection is False
    assert watch_me.kind == "movie"
    assert watch_me.tokens == ("all", "of", "me")
    assert parse_request("all of me tv show").kind == "movie"


def test_trailing_all_seasons_and_tv_show_are_stripped():
    pack = parse_request("Perfect strangers tv show all seasons")
    assert pack.collection is True
    assert pack.kind == "show"
    assert pack.season is None
    assert pack.tokens == ("perfect", "strangers")
    assert pack.franchise == "Perfect strangers"
    assert cleaned_title("Perfect strangers tv show all seasons") == "Perfect strangers"

    # Bare trailing "all" (and typos like espisodes) also fill the show.
    bare_all = parse_request("mr ed tv show all")
    assert bare_all.collection is True
    assert bare_all.kind == "show"
    assert bare_all.tokens == ("mr", "ed")
    assert cleaned_title("mr ed tv show all") == "mr ed"
    typo = parse_request("mr ed tv show all espisodes")
    assert typo.collection is True
    assert typo.tokens == ("mr", "ed")
    # "Title all tv shows" word order.
    flipped = parse_request("mr ed all tv shows")
    assert flipped.collection is True
    assert flipped.kind == "show"
    assert flipped.tokens == ("mr", "ed")
    assert cleaned_title("mr ed all tv shows") == "mr ed"
    assert parse_request("clerks all movies").collection is True
    assert parse_request("clerks all movies").kind == "movie"
    # Do not treat "all of …" mid-phrase as a trailing pack cue.
    assert parse_request("watch all of the office").collection is False
    rescued = parse_request("watch all of the office all tv shows")
    assert rescued.collection is True
    assert rescued.kind == "show"
    assert rescued.tokens == ("office",)
    me = parse_request("all of me all tv shows")
    assert me.collection is False
    assert me.kind == "movie"
    watch_me = parse_request("watch all of me all tv shows")
    assert watch_me.collection is False
    assert watch_me.kind == "movie"
    bare_movie = parse_request("clerks all")
    assert bare_movie.collection is True
    assert bare_movie.kind is None
    assert cleaned_title("watch all of the office all tv shows") == "office"
    assert cleaned_title("all of me all tv shows") == "all of me"

    episodes = parse_request("The nanny tv show all episodes")
    assert episodes.collection is True
    assert episodes.kind == "show"
    assert episodes.season is None
    assert episodes.tokens == ("nanny",)
    assert episodes.franchise == "The nanny"
    assert cleaned_title("The nanny tv show all episodes") == "The nanny"
    assert parse_request("all episodes of The Nanny").collection is True
    assert parse_request("all episodes of The Nanny").tokens == ("nanny",)

    for phrase in (
        "The nanny tv show every season",
        "The nanny tv show each episode",
    ):
        req = parse_request(phrase)
        assert req.collection is True, phrase
        assert req.kind == "show", phrase
        assert req.tokens == ("nanny",), phrase
        assert cleaned_title(phrase) == "The nanny", phrase

    for phrase in (
        "every seasons of The Nanny",
        "each episode of The Nanny",
    ):
        req = parse_request(phrase)
        assert req.collection is True, phrase
        assert req.kind == "show", phrase
        assert req.tokens == ("nanny",), phrase
        assert cleaned_title(phrase) == "Nanny", phrase

    office_tv = parse_request("all seasons of the office tv show")
    assert office_tv.collection is True
    assert office_tv.kind == "show"
    assert office_tv.tokens == ("office",)
    assert office_tv.franchise == "office"
    assert cleaned_title("all seasons of the office tv show") == "office"

    season = parse_request("Perfect strangers tv show all seasons s01")
    assert season.collection is False
    assert season.kind == "show"
    assert season.season == 1
    assert season.tokens == ("perfect", "strangers")
    assert season.franchise is None

    # Kind before S01 without "all seasons" must match cleaned_title.
    bare = parse_request("Breaking Bad tv show S01")
    assert bare.tokens == ("breaking", "bad")
    assert bare.season == 1
    assert cleaned_title("Breaking Bad tv show S01") == "Breaking Bad"

    # Combined leading set + trailing all seasons keeps a clean franchise.
    office = parse_request("all of the office tv show all seasons")
    assert office.collection is True
    assert office.kind == "show"
    assert office.tokens == ("office",)
    assert office.franchise == "office"

    hit = Hit(
        name="Perfect.Strangers.S01.1080p.WEBRip.x265",
        info_hash="ab" * 20,
        seeders=10,
        size=1,
    )
    assert matching_hits("Perfect strangers tv show all seasons s01", [hit])
    assert matching_hits("Breaking Bad tv show S01", [
        Hit(name="Breaking.Bad.S01.1080p", info_hash="cd" * 20, seeders=5, size=1),
    ])
    assert franchise_match(("perfect", "strangers"), tokenize(hit.name))


def test_sequel_numbers_keep_toy_story_apart_from_its_sequels():
    assert tokenize("Toy Story 2") == ["toy", "story", "2"]
    assert tokenize("Clerks II") == ["clerks", "2"]
    assert not phrase_match(("toy", "story"), tokenize("Toy Story 2"))
    assert phrase_match(("toy", "story", "2"), tokenize("Toy Story 2"))
    assert phrase_match(("clerks",), tokenize("Clerks"))
    assert not phrase_match(("clerks",), tokenize("Clerks II"))


def test_phrase_rejects_a_sequel_and_allows_a_franchise_prefix():
    matrix = tokenize("The Matrix")
    reloaded = tokenize("The Matrix Reloaded 2003 1080p BluRay")
    awakens = tokenize("Star Wars The Force Awakens 2015 1080p")
    assert phrase_match(("matrix",), matrix)
    assert not phrase_match(("matrix",), reloaded)
    assert phrase_match(("matrix", "reloaded"), reloaded)
    assert phrase_match(("force", "awakens"), awakens)
    assert not phrase_match(("office",), tokenize("Office Space 1999"))
    assert phrase_match(("office",), tokenize("The Office"))


def test_single_token_title_does_not_match_a_longer_suffix():
    # Regression: "The Boy" / "boy" matched standup and adult titles ending in Boy.
    assert phrase_match(("boy",), tokenize("The Boy 2016"))
    assert not phrase_match(("boy",), tokenize("Nick Kroll Little Big Boy 2022"))
    assert not phrase_match(
        ("boy",),
        tokenize("Sirina 106th Amateur I Showed My Pussy To The Delivery Boy"),
    )
    assert not phrase_match(("boy",), tokenize("The Boys 2019"))


def test_trailer_segment_skips_extras_not_trailer_park_boys():
    assert is_sample_or_trailer("Movie.Name.Trailer")
    assert is_sample_or_trailer("Movie.Name.Trailer.1080p")
    assert is_sample_or_trailer("Movie-Name-Sample-1080p")
    assert is_sample_or_trailer("sample")
    assert not is_sample_or_trailer("Trailer.Park.Boys.S01E01")
    assert not is_sample_or_trailer("The.Trailer")
    assert not is_sample_or_trailer("Biosample")
    assert not is_sample_or_trailer("Foo.Sampler")
    assert not is_sample_or_trailer("Trailer.2013.1080p")


def test_numeric_and_tag_word_titles_stay_requestable():
    assert parse_request("1408").tokens == ("1408",)
    film_2012 = parse_request("2012")
    assert film_2012.tokens == ("2012",)
    # Year-as-title must not force theatrical-year filtering (film 2012 → 2009).
    assert film_2012.year is None
    assert parse_request("Room 237").tokens == ("room", "237")
    assert parse_request("Internal Affairs").tokens == ("internal", "affairs")
    assert parse_request("Complete Unknown").tokens == ("complete", "unknown")
    assert parse_request("Season of the Witch").tokens == ("season", "of", "witch")
    assert cleaned_title("1408.2007.1080p.BluRay") == "1408"
    assert cleaned_title("Complete.Unknown.2024.1080p") == "Complete Unknown"
    assert cleaned_title("2012.2009.1080p.BluRay") == "2012"
    assert cleaned_title("2012.2009.WEB.1080p") == "2012"
    assert cleaned_title("2012.2009.COMPLETE.1080p") == "2012"
    assert cleaned_title("2012.2009.REMASTERED.1080p") == "2012"
    assert cleaned_title("The.Web.2014.1080p.BluRay") == "The Web"
    assert cleaned_title("The.Web.2014.WEB.H264") == "The Web"
    assert cleaned_title("Planes.WEB.1080p.BluRay") == "Planes"
    assert cleaned_title("Example.Show.2020.WEB.DL.x264") == "Example Show"
    assert matching_hits(
        "Planes", [Hit("Planes.WEB.1080p.BluRay", "aa" * 20, 10, 1)],
    )
    assert matching_hits(
        "Example Show",
        [Hit("Example.Show.2020.WEB.DL.x264", "aa" * 20, 10, 1)],
    )
    assert not matching_hits(
        "Deep", [Hit("Deep.Web.2015.1080p.BluRay", "aa" * 20, 10, 1)],
    )
    assert matching_hits(
        "Deep Web", [Hit("Deep.Web.2015.1080p.BluRay", "aa" * 20, 10, 1)],
    )
    assert cleaned_title("Example.Show.2020.PROPER") == "Example Show"
    assert cleaned_title("Example.Show.2020.REPACK.EXTENDED") == "Example Show"
    assert cleaned_title("Cut.Throat.Island.1995.1080p.PROPER") == "Cut Throat Island"
    assert cleaned_title("Web.Therapy.2011.1080p") == "Web Therapy"
    assert cleaned_title("Deep.Web.2015.1080p.BluRay") == "Deep Web"
    assert cleaned_title("Final.Cut.2004.1080p") == "Final Cut"
    assert cleaned_title("Rough.Cut.1980.1080p") == "Rough Cut"
    assert cleaned_title("Charlottes.Web.2006.1080p") == "Charlottes Web"
    assert cleaned_title("Charlotte's.Web.2006.1080p") == "Charlotte's Web"
    assert cleaned_title("2012.2009.SPECIAL.EDITION.1080p") == "2012"
    assert cleaned_title("2012.2009.IMAX.1080p") == "2012"
    assert cleaned_title("Directors.Cut.1080p") == "Directors Cut"
    assert cleaned_title("Alien.Directors.Cut.1979.1080p") == "Alien"
    assert matching_hits(
        "Alien", [Hit("Alien.Directors.Cut.1979.1080p", "aa" * 20, 10, 1)],
    )
    assert cleaned_title("Planes.WEB") == "Planes"
    assert cleaned_title("Web.2015.1080p.BluRay") == "Web"
    assert matching_hits(
        "2012",
        [
            Hit("2012.2009.1080p.BluRay", "aa" * 20, 10, 1),
            Hit("2012.2009.WEB.1080p", "bb" * 20, 10, 1),
        ],
    )
    assert matching_hits(
        "The Web",
        [
            Hit("The.Web.2014.1080p.BluRay", "aa" * 20, 10, 1),
            Hit("The.Web.2014.WEB.H264", "bb" * 20, 10, 1),
        ],
    )
    assert not is_junk_release("Cam.2018.1080p.BluRay")
    assert is_junk_release("Something.2018.CAM.mkv")


def test_year_request_rejects_yearless_and_cam_junk():
    hits = [
        Hit("Alien.1080p.BluRay", "aa" * 20, 50, 1),
        Hit("Alien.1979.1080p.BluRay", "bb" * 20, 10, 1),
        Hit("Alien.CAM", "cc" * 20, 99, 1),
    ]
    matched = matching_hits("Alien 1979", hits)
    assert [hit.info_hash for hit in matched] == ["bb" * 20]
    assert is_junk_release("Alien.CAM")
    assert is_junk_release("Movie.2020.HDTS")
    assert not is_junk_release("Alien.1979.1080p.BluRay")


def test_the_boy_lookup_does_not_queue_adult_or_standup_hits():
    from plex_queue.models import Hit

    porn = Hit(
        name="3b67ad Sirina 106th Amateur I Showed My Pussy To The Delivery Boy",
        info_hash="aa" * 20,
        seeders=1,
        size=1,
    )
    standup = Hit(
        name="Nick.Kroll.Little.Big.Boy.2022.1080p.WEBRip",
        info_hash="bb" * 20,
        seeders=50,
        size=1,
    )
    whale = Hit(
        name="The.Whale.2022.1080p.BluRay",
        info_hash="cc" * 20,
        seeders=40,
        size=1,
    )
    real = Hit(
        name="The.Boy.2016.1080p.BluRay.x264.DTS-JYK",
        info_hash="dd" * 20,
        seeders=12,
        size=1,
    )
    mirrored = Hit(
        name=(
            "www.UIndex.org - The Boy 2016 UHD BluRay 1080p DD Atmos 5.1 "
            "DoVi HDR10 x265-SM737"
        ),
        info_hash="ff" * 20,
        seeders=8,
        size=1,
    )
    wrong_year = Hit(
        name="The.Boy.2015.1080p.BluRay",
        info_hash="ee" * 20,
        seeders=30,
        size=1,
    )
    matched = matching_hits(
        "The Boy 2016", [porn, standup, whale, real, mirrored, wrong_year],
    )
    assert {hit.info_hash for hit in matched} == {real.info_hash, mirrored.info_hash}
    assert matching_hits("The boy movie", [porn, standup, real]) == [real]


def test_is_adult_release_flags_explicit_torrent_names():
    from plex_queue.place import cleaned_title
    from plex_queue.titles import is_adult_release

    assert is_adult_release(
        "Sirina 106th Amateur I Showed My Pussy To The Delivery Boy"
    )
    assert is_adult_release("Some.Title.XXX.1080p")
    assert is_adult_release("Some.Title.XXX.PORN.1080p")
    # Vin Diesel franchise must still queue.
    assert not is_adult_release("xXx.2002.1080p.BluRay")
    assert not is_adult_release("xXx.2002.Remastered.1080p")
    assert not is_adult_release("xXx Return of Xander Cage 2017")
    assert not is_adult_release("xXx State of the Union 2005 1080p")
    assert is_adult_release("XXX Hot Girl 1080p")
    assert is_adult_release("XXX.Return.of.the.Babysitter")
    assert is_adult_release("Step.Mom.Amateur")
    assert not is_adult_release("Stepmom 1998 1080p")
    assert not is_adult_release("The.Boy.2016.1080p.BluRay")
    assert not is_adult_release("Sex Education S01")
    assert phrase_match(
        ("boy",),
        tokenize(cleaned_title("The.Boy.2016.1080p.WEB-DL.x264") or ""),
    )
    assert cleaned_title("Toy.Story.2.2010.1080p.BluRay") == "Toy Story 2"
    assert (
        cleaned_title(
            "Planes.Trains.And.Automobiles.1987.1080p.BluRay.1400MB.DD5.1.x264-GalaxyRG"
        )
        == "Planes Trains And Automobiles"
    )
    assert (
        cleaned_title("Planes Trains And Automobiles 1987 1080p DD 5 1 BluRay")
        == "Planes Trains And Automobiles"
    )
    assert (
        cleaned_title(
            "Planes Trains And Automobiles 1987 1080p BluRay 1400MB DD5 1"
        )
        == "Planes Trains And Automobiles"
    )
    assert cleaned_title("3.10.To.Yuma.2007.1080p.BluRay") == "3 10 To Yuma"
    assert phrase_match(
        ("toy", "story", "2"),
        tokenize(cleaned_title("Toy.Story.2.2010.1080p.BluRay") or ""),
    )
    assert cleaned_title("3b67ad The Boy 2016 1080p") == "The Boy"
    # Tracker/TLD strip must not eat real title words.
    assert cleaned_title("Me Before You 2016 1080p") == "Me Before You"
    assert cleaned_title("To Kill a Mockingbird 1962") == "To Kill a Mockingbird"
    assert cleaned_title("Six-Pack.1982.1080p") == "Six-Pack"
    assert cleaned_title(
        "www.UIndex.org - The Boy 2016 UHD BluRay 1080p DD Atmos 5.1 "
        "DoVi HDR10 x265-SM737"
    ) == "The Boy"


def test_guest_bracket_kind_and_season_cues():
    for phrase in (
        "Flipped, [tv show season 01]",
        "Flipped [tv show season 1]",
        "Flipped tv show season 01",
    ):
        req = parse_request(phrase)
        assert req.kind == "show", phrase
        assert req.season == 1, phrase
        assert req.tokens == ("flipped",), phrase
        assert req.collection is False, phrase
        assert cleaned_title(phrase) == "Flipped", phrase

    show = parse_request("Flipped [tv show]")
    assert show.kind == "show"
    assert show.season is None
    assert show.collection is True
    assert show.tokens == ("flipped",)
    assert cleaned_title("Flipped [tv show]") == "Flipped"

    # Release-group brackets stay out of the cleaned title.
    assert cleaned_title("Flipped S01 [eztv.re]") == "Flipped"
    # Bare [tv season N] is not a supported cue (would leave a "tv" token).
    odd = parse_request("Flipped [tv season 01]")
    assert "tv" not in odd.tokens


def test_combine_follow_up_season_and_title():
    assert combine_follow_up("The Office", "season", "1") == "The Office S01"
    assert combine_follow_up("The Office", "season", "S02") == "The Office S02"
    assert combine_follow_up("The Office", "season", "season 3") == "The Office season 3"
    assert combine_follow_up("The Office", "season", "S01E03") == "The Office S01E03"
    assert combine_follow_up("The Office", "season", "tv show") == "The Office tv show"
    assert combine_follow_up("The Office", "season", "all") == "The Office tv show"
    assert (
        combine_follow_up("The Office", "season", "Ted Lasso S01")
        == "Ted Lasso S01"
    )
    assert combine_follow_up("In", "title", "ception") == "In ception"
    assert "tt0133093" in combine_follow_up("In", "title", "https://www.imdb.com/title/tt0133093/")
