from __future__ import annotations

import re
from dataclasses import dataclass

TAGS = {
    "1080p", "720p", "2160p", "480p", "576p", "4k", "uhd", "hdr", "hdr10",
    "hdr10plus", "dovi", "dolby", "vision", "dv", "sdr", "bluray", "brrip",
    "bdrip", "webrip", "webdl", "web", "hdtv",
    "hdrip", "dvdrip", "dvd", "remux", "x264", "x265", "h264", "h265", "hevc",
    "avc", "aac", "ac3", "dts", "truehd", "atmos", "ddp", "dd", "amzn", "nf", "hmax",
    "dsnp", "atvp", "extended", "proper", "repack", "internal", "limited",
    "unrated", "theatrical", "directors", "cut", "multi", "subs", "subbed",
    "dubbed", "10bit", "8bit", "yts", "yify", "rarbg", "ettv", "eztv", "cam", "hdts",
    "hdcam", "complete", "season", "pack", "hc", "sparks", "flux", "ntb", "cakes",
    "dl",  # leftover from WEB-DL when the hyphen is normalized
}
# Words that are also real film/show titles — never strip them when tokenizing
# user queries ("Internal Affairs", "Season of the Witch", "Complete Unknown").
TITLE_WORDS_IN_TAGS = frozenset({
    "complete", "internal", "season", "pack", "cut", "web", "limited",
    "extended", "proper", "repack", "theatrical", "directors", "unrated",
    "multi", "subs", "subbed", "dubbed", "hc", "dl", "dvd", "remux",
})
# Technical release tags only (codecs, sources, groups).
QUERY_TAGS = frozenset(TAGS - TITLE_WORDS_IN_TAGS)
# Filename cleaner strips TAGS, except title-head words that must survive
# scene names ("Complete Unknown", "Internal Affairs", "Season of the Witch").
CLEAN_TITLE_KEEP = frozenset({"complete", "internal", "season", "pack"})
CLEAN_TAGS = frozenset(TAGS - CLEAN_TITLE_KEEP)
# Edition leftovers that are not TAGS but still not a year-as-title film name.
YEAR_TITLE_NOISE = frozenset({
    "remastered", "hybrid", "restored", "criterion", "anniversary", "edition",
    "special", "imax", "hd", "uhd", "open", "matte", "unrated", "theatrical",
    "reedit", "reimagined",
})
# Soft tags that often end real titles (Deep Web, Final Cut). Trailing strip
# keeps these unless a hard release tag follows in the same trailing run.
SOFT_TITLE_TAGS = frozenset({
    "web", "cut", "limited", "extended", "theatrical", "unrated", "directors",
})
# When a hard tag follows (Deep.Web.1080p vs Planes.WEB.1080p), only keep the
# soft token for known title endings — otherwise it is a source marker.
# (head_word, soft_tag) kept when a hard quality tag follows — "web" is usually
# a source marker (Planes.WEB.1080p), so only known "* Web" titles are listed.
# "cut" is handled separately (almost always a title/edition word).
SOFT_TITLE_PAIRS = frozenset({
    ("deep", "web"),
    ("the", "web"),
    ("dark", "web"),
    ("charlotte", "web"),
    ("charlottes", "web"),
    ("directors", "cut"),
    ("director", "cut"),
})
_JUNK_RELEASE = re.compile(
    r"(?i)(?:^|[\s.\-_\[\(])"
    r"(?:cam|hdcam|hdts|ts|telesync|tc|telecine|scr|screener|dvdscr)"
    r"(?:$|[\s.\-_\]\)])"
)
# Site names that prefix torrent titles ("www UIndex org - Title"). TLDs are
# stripped only immediately after www/site — never as bare leading title words
# ("Me Before You", "To Kill a Mockingbird").
TRACKER_SITES = frozenset({
    "uindex", "torrenting", "rarbg", "eztv", "ettv", "yts", "yify", "piratebay",
    "1337x", "limetorrents", "torrentgalaxy", "tgx", "publichd",
})
TRACKER_TLDS = frozenset({
    "org", "com", "net", "to", "me", "cc", "info", "tv", "co", "uk",
})
# Hyphenated codec/audio + group (DTS-JYK, x265-RARBG). Broader TAGS like
# "pack"/"internal" must not kill real title compounds (Six-Pack).
RELEASE_CODEC_TAGS = frozenset({
    "x264", "x265", "h264", "h265", "hevc", "avc", "aac", "ac3", "dts",
    "truehd", "atmos", "ddp", "dd", "bluray", "brrip", "bdrip", "webrip",
    "webdl", "web", "hdtv", "hdrip", "dvdrip", "remux", "10bit", "8bit",
})
ARTICLES = {"a", "an", "the", "and"}

YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
SEASON_EP = re.compile(r"\bs(\d{1,2})e(\d{1,2})\b", re.IGNORECASE)
SEASON_ONLY = re.compile(r"\bs(\d{1,2})\b", re.IGNORECASE)
X_EP = re.compile(r"\b(\d{1,2})x(\d{2})\b", re.IGNORECASE)
SEASON_WORD = re.compile(r"\bseason\s+(\d{1,2})\b", re.IGNORECASE)
EP_WORD = re.compile(r"\bepisode\s+(\d{1,2})\b", re.IGNORECASE)
HEIGHT = re.compile(r"\b(2160|1080|720|576|480)[pi]\b|\b4k\b|\buhd\b", re.IGNORECASE)
COLLECTION_WORD = re.compile(
    r"\b(trilogy|duology|quadrilogy|quadriology|saga|anthology|collection|boxset|box\s+set)\b",
    re.IGNORECASE,
)
# Optional "the" so "all of ted lasso" and "all of the office" both work.
SET_OF = re.compile(r"^(?:all|every)\s+of\s+(?:the\s+)?(.+)$", re.IGNORECASE)
SET_KIND = re.compile(
    r"^(?:all|every)\s+(?:the\s+)?(.+?)\s+(?:movies|movie|films|film)$",
    re.IGNORECASE,
)
SET_SHOW_KIND = re.compile(
    r"^(?:all|every)\s+(?:the\s+)?(.+?)\s+(?:tv\s+shows?|tv\s+series|series)$",
    re.IGNORECASE,
)
# "all/every/each season(s)|episode(s) of X"
ALL_SEASONS = re.compile(
    r"^(?:all|every|each)\s+(?:seasons?|episodes?)\s+(?:of\s+(?:the\s+)?)?(.+)$",
    re.IGNORECASE,
)
# "mr ed all tv shows" / "clerks all movies" (all|every|each before kind words).
TRAILING_ALL_KIND = re.compile(
    r"\s+(?:all|every|each)\s+"
    r"(?P<kind>tv\s+shows?|tv\s+series|series|shows?|movies?|films?)"
    r"(?=\s*$|\s+(?:s\d{1,2}\b|season\b|e\d{1,2}\b|\d{1,2}x\d{1,2}\b))",
    re.IGNORECASE,
)
# Trailing pack cue: "… all", "… all seasons/episodes", "… every", also before S01.
# Require EOS or a season marker after the cue so "watch all of …" is not stripped.
TRAILING_ALL_SEASONS = re.compile(
    r"\s+(?:all|every|each)"
    r"(?:\s+(?:seasons?|episodes?|eps?|espisodes?))?"
    r"(?=\s*$|\s+(?:s\d{1,2}\b|season\b|e\d{1,2}\b|\d{1,2}x\d{1,2}\b))",
    re.IGNORECASE,
)
TRAILING_SET_MOVIE = re.compile(
    r"\s+(?:movies|movie|films|film)$",
    re.IGNORECASE,
)
TRAILING_SET_SHOW = re.compile(
    r"\s+(?:tv\s+shows?|tv\s+series|series|shows?)$",
    re.IGNORECASE,
)
SET_LIMIT = {"trilogy": 3, "duology": 2, "quadrilogy": 4, "quadriology": 4}
MAX_SHOW_SEASONS = 40
RESOLUTION_NUMBERS = {"480", "576", "720", "1080", "2160"}
ROMAN_SEQUEL = {
    "ii": "2", "iii": "3", "iv": "4", "vi": "6", "vii": "7", "viii": "8",
    "ix": "9", "xi": "11", "xii": "12",
}
IMDB_ID = re.compile(r"\b(tt\d{7,8})\b", re.IGNORECASE)
IMDB_URL = re.compile(r"https?://(?:www\.)?imdb\.com/\S*", re.IGNORECASE)
LEADING_KIND = re.compile(
    r"^\s*(movie|film|tv\s+show|tv\s+series|tv|series|show)\b[\s:,\-]*",
    re.IGNORECASE,
)
TRAILING_MOVIE = re.compile(r"[\s:,\-]*(movie|film)\s*$", re.IGNORECASE)
TRAILING_SHOW = re.compile(
    r"[\s:,\-]*(tv\s+shows?|tv\s+series|series)\s*$",
    re.IGNORECASE,
)
# After stripping "all seasons", "tv show" may sit before S01 rather than at EOS.
# Do not match bare "show" — titles like "Example Show S01" must keep Show.
KIND_BEFORE_SEASON = re.compile(
    r"[\s:,\-]*(?:tv\s+shows?|tv\s+series|series|movie|film)\b"
    r"(?=\s+(?:s\d{1,2}\b|season\b|e\d{1,2}\b|\d{1,2}x\d{1,2}\b))",
    re.IGNORECASE,
)
KIND_ONLY = re.compile(
    r"^(?:movie|film|tv\s+show|tv\s+series|tv|series|show)$",
    re.IGNORECASE,
)
# Bracket/brace contents that are user kind/season cues (not release groups).
# Require "tv show" (not bare tv/show) so leftovers are not left in tokens.
_USER_CUE_INNER = re.compile(
    r"(?i)^\s*(?:"
    r"(?:movie|film|tv\s+shows?|tv\s+series|series)"
    r"(?:\s+(?:s\d{1,2}(?:e\d{1,2})?|season\s+\d{1,2}"
    r"(?:\s+episode\s+\d{1,2})?))?"
    r"|"
    r"(?:s\d{1,2}(?:e\d{1,2})?|season\s+\d{1,2}(?:\s+episode\s+\d{1,2})?)"
    r")\s*$"
)
# Leftover multi-word kind cues after season/kind extraction (not bare "show").
_RESIDUAL_KIND_CUE = re.compile(
    r"(?i)(?:^|\s)(?:tv\s+shows?|tv\s+series|tv\s+show|movies?|films?)(?=\s|$)",
)


@dataclass(frozen=True)
class Request:
    raw: str
    tokens: tuple[str, ...]
    year: int | None
    season: int | None
    episode: int | None
    kind: str | None = None
    imdb_id: str | None = None
    collection: bool = False
    franchise: str | None = None
    collection_limit: int | None = None


def is_year(token: str) -> bool:
    return bool(re.fullmatch(r"(?:19|20)\d{2}", token))


def screen_height(width: int | None, height: int | None) -> int | None:
    """The resolution Plex shows, not the raw frame height.

    A 2.35:1 movie in a 1080p file is often 1920x796. Plex calls that 1080p
    because the picture is 1920 wide.
    """
    wide = int(width or 0)
    high = int(height or 0)
    if wide >= 3840 or high >= 2160:
        return 2160
    if wide >= 1920 or high >= 1080:
        return 1080
    if wide >= 1280:
        return 720
    if high > 0:
        return high
    return None


def video_height(name: str) -> int | None:
    match = HEIGHT.search(name)
    if not match:
        return None
    token = match.group(0).lower()
    if token in {"4k", "uhd"}:
        return 2160
    return int(match.group(1))


def is_junk_release(name: str) -> bool:
    """True for CAM/TS/screener-style releases that should not be queued."""
    text = str(name or "").strip()
    if not text or not _JUNK_RELEASE.search(text):
        return False
    # Theatrical Cam (2018): title head is Cam before the year, not a CAM rip.
    if re.match(r"(?i)^cam(?:[\s._-]+)(?:19|20)\d{2}\b", text):
        return False
    return True


def tokenize(text: str) -> list[str]:
    text = text.lower().replace("&", " and ")
    # Possessives: "rocko's" / "rocco's" → rocko / rocco (not a stray "s" token).
    text = re.sub(r"['\u2019]s\b", "", text)
    text = text.replace("'", "").replace("\u2019", "")
    text = SEASON_EP.sub(" ", text)
    text = X_EP.sub(" ", text)
    text = SEASON_ONLY.sub(" ", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    tokens = []
    for token in text.split():
        # Keep title-safe words that also appear in release TAGS.
        if token in QUERY_TAGS or token in ARTICLES:
            continue
        token = ROMAN_SEQUEL.get(token, token)
        if token.isdigit() and not is_year(token):
            # Drop resolution widths only — keep title numbers (1408, 237, 451).
            if token in RESOLUTION_NUMBERS:
                continue
        tokens.append(token)
    return tokens


def kind_word(text: str) -> str | None:
    """A reply that is only 'movie' or 'show', with no title in it."""
    match = KIND_ONLY.fullmatch(text.strip())
    if not match:
        return None
    return _kind_label(match.group(0))


def unwrap_user_cue_brackets(text: str) -> str:
    """Turn ``[tv show season 01]``-style cues into plain text; leave other brackets."""

    def _repl(match: re.Match[str]) -> str:
        inner = match.group(1)
        if _USER_CUE_INNER.match(inner):
            return f" {inner.strip()} "
        return match.group(0)

    return re.sub(r"[\[{]([^\[\]{}]*)[\]}]", _repl, text)


def combine_follow_up(base: str, mode: str, reply: str) -> str:
    """Merge a short follow-up reply with the title we asked about.

    ``mode`` is ``season`` (which season?) or ``title`` (tell me more).
    """
    base = " ".join(str(base or "").split())
    reply = " ".join(str(reply or "").split())
    if not reply:
        return base
    if not base:
        return reply
    if IMDB_ID.search(reply) or IMDB_URL.search(reply):
        return reply
    if mode == "season":
        parsed = parse_request(reply)
        # A full new title that already names a season stands alone.
        if parsed.season is not None and len("".join(parsed.tokens)) >= 3:
            return reply
        if (
            SEASON_EP.search(reply)
            or X_EP.search(reply)
            or SEASON_WORD.search(reply)
            or SEASON_ONLY.search(reply)
            or EP_WORD.search(reply)
        ):
            return f"{base} {reply}"
        if re.fullmatch(r"\d{1,2}", reply):
            number = int(reply)
            if 1 <= number <= MAX_SHOW_SEASONS:
                return f"{base} S{number:02d}"
        lowered = reply.casefold()
        if lowered in {
            "all", "all seasons", "every season", "every seasons",
            "all episodes", "every episode",
        }:
            return f"{base} tv show"
        chosen = kind_word(reply)
        if chosen == "show":
            return f"{base} tv show"
        if chosen == "movie":
            return f"{base} movie"
        return f"{base} {reply}"
    # mode == "title": treat the reply as more of the same title.
    return f"{base} {reply}"


def parse_request(text: str) -> Request:
    raw = text.strip()
    imdb_id = None
    match = IMDB_ID.search(raw)
    if match:
        imdb_id = match.group(1).lower()
        work = IMDB_URL.sub(" ", raw)
        work = IMDB_ID.sub(" ", work)
    else:
        work = raw
    # Guest phrasing often wraps kind/season in brackets: "Title, [tv show season 01]".
    work = unwrap_user_cue_brackets(work)
    # Strip trailing pack cues before set/kind handling:
    # "Title all tv shows", "Title tv show all", "… all episodes".
    had_trailing_all_seasons = False
    trailing_pack_kind = None
    kind_pack = TRAILING_ALL_KIND.search(work)
    if kind_pack:
        had_trailing_all_seasons = True
        label = kind_pack.group("kind").lower()
        trailing_pack_kind = (
            "movie" if ("movie" in label or "film" in label) else "show"
        )
        work = TRAILING_ALL_KIND.sub(" ", work)
    if TRAILING_ALL_SEASONS.search(work):
        had_trailing_all_seasons = True
        work = TRAILING_ALL_SEASONS.sub(" ", work)
    explicit = _explicit_kind(work)
    # Resolve "all of the …" before stripping trailing kind words so
    # "all of the office tv show" keeps enough context to mark a show set.
    subject, set_kind = _set_subject(work)
    limit = None
    if subject is not None:
        work = subject
        collection = True
        if set_kind and explicit is None:
            explicit = set_kind
    else:
        collection = False
        work = LEADING_KIND.sub(" ", work)
        work = TRAILING_MOVIE.sub(" ", work)
        work = TRAILING_SHOW.sub(" ", work)
    # Kind words may sit before S01 rather than at end-of-string.
    work = KIND_BEFORE_SEASON.sub(" ", work)
    season = episode = year = None
    match = SEASON_EP.search(work)
    if match:
        season, episode = int(match.group(1)), int(match.group(2))
        work = SEASON_EP.sub(" ", work)
    else:
        match = X_EP.search(work)
        if match:
            season, episode = int(match.group(1)), int(match.group(2))
            work = X_EP.sub(" ", work)
        else:
            match = SEASON_WORD.search(work)
            if match:
                season = int(match.group(1))
                work = SEASON_WORD.sub(" ", work)
            match = EP_WORD.search(work)
            if match:
                episode = int(match.group(1))
                work = EP_WORD.sub(" ", work)
            if season is None:
                match = SEASON_ONLY.search(work)
                if match:
                    season = int(match.group(1))
                    work = SEASON_ONLY.sub(" ", work, count=1)
    match = YEAR.search(work)
    if match:
        year = int(match.group(0))
        work = YEAR.sub(" ", work)
    # Trailing pack cue with no Sxx → collection fill.
    # With Sxx → normal single-season request on the cleaned title.
    if had_trailing_all_seasons and season is None and episode is None:
        # After stripping "… all tv shows", leftover may be "watch all of X"
        # or "all of me" — rescue a real set, and do not force a false one.
        if subject is None:
            candidate = work.strip()
            embedded = re.search(
                r"(?i)\b((?:all|every)\s+of\s+.+)$", candidate,
            )
            if embedded:
                candidate = embedded.group(1).strip()
            again_subject, again_kind = _set_subject(candidate)
            if again_subject is not None:
                work = again_subject
                subject = again_subject
                collection = True
                if again_kind and (
                    explicit is None or explicit == trailing_pack_kind
                ):
                    explicit = again_kind
            elif embedded is not None:
                # "all of me" / "watch all of me" + trailing pack → film title.
                had_trailing_all_seasons = False
                work = candidate
                if trailing_pack_kind and explicit == trailing_pack_kind:
                    explicit = _explicit_kind(work)
        if had_trailing_all_seasons:
            collection = True
            # Bare "Title all" stays kind-unclear (movie vs show prompt).
            # "Title all movies/tv shows" / "… tv show all" already set explicit.
            if explicit is None and trailing_pack_kind:
                explicit = trailing_pack_kind
    limited = COLLECTION_WORD.search(work)
    if limited:
        collection = True
        limit = SET_LIMIT.get(limited.group(1).lower())
        work = COLLECTION_WORD.sub(" ", work)
    # An episode number without a season is incomplete for matching and search.
    if episode is not None and season is None:
        episode = None
    if season or episode:
        kind = None if explicit == "movie" else "show"
    elif explicit:
        kind = explicit
    elif collection and limit is not None:
        # "matrix trilogy" and similar are movie sets.
        kind = "movie"
    else:
        # Bare "all of X" stays unclear so the bot can ask movie vs TV show.
        kind = None
    # Known films win over show/collection cues (including "… all tv shows").
    me = all_of_me_title(work)
    if me and season is None and episode is None:
        work = me
        kind = "movie"
        collection = False
    else:
        film = film_show_title(work)
        if film and season is None and episode is None:
            work = film
            kind = "movie"
            collection = False
        elif kind == "show" and season is None and episode is None and not collection:
            # "Title tv show" / "tv show Title" with no Sxx → fill every season.
            collection = True
    # Remaining brackets (release groups / unsupported cues) → spaces.
    work = re.sub(r"[\[\]{}]", " ", work)
    # Drop residual kind cue phrases so they never become search tokens.
    work = _RESIDUAL_KIND_CUE.sub(" ", work)
    # Unsupported cues like "[tv season 01]" leave a bare "tv" after season extract.
    if season is not None:
        work = re.sub(r"(?i)(?:^|\s)tv(?=\s|$)", " ", work)
    franchise = " ".join(work.split()) if collection else None
    tokens = tuple(tokenize(work))
    # Bare year titles ("2012", "movie 2012") — year was stripped from work.
    # Clear Request.year so library/year filters use the theatrical year on disk
    # (the film 2012 is 2009), while tokens still carry the title "2012".
    if not tokens and year is not None and season is None and episode is None:
        tokens = (str(year),)
        year = None
    return Request(
        raw, tokens, year, season, episode, kind, imdb_id,
        collection, franchise, limit,
    )


def all_of_me_title(text: str) -> str | None:
    """Return 'all of me' when text is that film title, optionally with a lead-in."""
    normalized = " ".join(text.split())
    match = re.search(r"(?i)\ball\s+of\s+me$", normalized)
    return match.group(0) if match else None


def film_show_title(text: str) -> str | None:
    """Return a known *Show film title when present (optionally with a lead-in)."""
    normalized = " ".join(text.split())
    match = re.search(r"(?i)\b(?:the\s+)?truman\s+show$", normalized)
    return match.group(0) if match else None


def title_before_season(text: str) -> str | None:
    """Text before the first SxxExx / Season N marker (show name, not episode title).

    ``I Spy - S03E05 - Philotimo`` → ``I Spy``. Returns None when no marker.
    """
    work = str(text or "").strip()
    if not work:
        return None
    probe = work.replace(".", " ").replace("_", " ")
    cut: int | None = None
    for pattern in (SEASON_EP, X_EP, SEASON_WORD):
        match = pattern.search(probe)
        if match:
            cut = match.start()
            break
    if cut is None:
        match = SEASON_ONLY.search(probe)
        if match:
            cut = match.start()
    if cut is None:
        return None
    head = probe[:cut].strip(" -._\t")
    head = " ".join(head.split())
    return head or None


def series_year(text: str) -> int | None:
    """Premiere year from a TV name. Only a year before Sxx is classified."""
    head = title_before_season(text)
    if head is not None:
        return parse_request(head).year
    return parse_request(text).year


def title_after_season(text: str) -> str | None:
    """Episode-title tail after the first SxxExx / Season N marker, if any."""
    work = str(text or "").strip()
    if not work:
        return None
    probe = work.replace(".", " ").replace("_", " ")
    end: int | None = None
    for pattern in (SEASON_EP, X_EP, SEASON_WORD):
        match = pattern.search(probe)
        if match:
            end = match.end()
            break
    if end is None:
        match = SEASON_ONLY.search(probe)
        if match:
            end = match.end()
    if end is None:
        return None
    tail = probe[end:].strip(" -._\t")
    # Drop a lone "Episode N" left after Season N stripping.
    tail = EP_WORD.sub(" ", tail)
    tail = " ".join(tail.split())
    return tail or None


# Pack/folder noise that can ride with keep-words (Complete Series, Full Season).
_PACK_NOISE_WORDS = frozenset({
    "series", "seasons", "season", "episode", "episodes", "eps", "espisodes",
    "complete", "internal", "pack", "full", "disc", "disk", "vol", "volume",
    "part", "cd", "batch",
})


def is_release_only_label(text: str) -> bool:
    """True when ``text`` is only resolution/release/pack tokens (not a show name).

    Single keep/pack words (``Episodes``, ``Internal``) stay usable show names;
    multi-word pack phrases (``The Complete Series``) and strong tags (``1080p``)
    do not.
    """
    raw_tokens = [
        part.strip(" -()[]{}").lower()
        for part in re.sub(r"[._]+", " ", str(text or "")).split()
        if part.strip(" -()[]{}")
    ]
    tokens = [token for token in raw_tokens if token not in ARTICLES]
    if not tokens:
        return True
    strong = (TAGS - CLEAN_TITLE_KEEP) | RESOLUTION_NUMBERS | RELEASE_CODEC_TAGS
    weak = CLEAN_TITLE_KEEP | _PACK_NOISE_WORDS
    junk = strong | weak
    expanded: list[str] = []
    for token in tokens:
        parts = [part for part in re.split(r"-+", token) if part]
        if not parts:
            continue
        if not all(part in junk for part in parts):
            return False
        expanded.extend(parts)
    if not expanded:
        return True
    if any(part in strong for part in expanded):
        return True
    # Only weak pack words left — need a phrase (Complete Series), not "Episodes".
    return len(expanded) >= 2


def _set_subject(text: str) -> tuple[str | None, str | None]:
    """Franchise inside 'all of …' phrases, plus movie/show when the phrase names it."""
    stripped = text.strip()
    match = ALL_SEASONS.match(stripped)
    if match:
        subject = match.group(1).strip()
        # Same as SET_OF: drop trailing "tv show" left in the capture.
        subject = TRAILING_SET_SHOW.sub("", subject)
        subject = TRAILING_SET_MOVIE.sub("", subject)
        return (_normalize_set_name(subject), "show")
    # Prefer "all of …" before "all … tv show" so "all of ted lasso tv show"
    # does not capture a leading "of" as part of the title.
    match = SET_OF.match(stripped)
    if match:
        has_the = bool(
            re.match(r"^(?:all|every)\s+of\s+the\s+", stripped, flags=re.IGNORECASE)
        )
        subject = match.group(1).strip()
        kind = None
        movie = TRAILING_SET_MOVIE.search(subject)
        show = TRAILING_SET_SHOW.search(subject)
        if movie and (not show or movie.start() >= show.start()):
            subject = TRAILING_SET_MOVIE.sub("", subject)
            kind = "movie"
        elif show:
            subject = TRAILING_SET_SHOW.sub("", subject)
            kind = "show"
        # Keep "all of me" / "all of me movie" as a normal title unless "the" or 2+ words.
        if not has_the and len(subject.split()) < 2:
            pass
        else:
            return (_normalize_set_name(subject), kind)
    match = SET_SHOW_KIND.match(stripped)
    if match:
        raw_subject = match.group(1).strip()
        # "all of me tv show" should not become a one-title "me" show set.
        if _false_of_singleton(raw_subject):
            pass
        else:
            return (_normalize_set_name(raw_subject), "show")
    match = SET_KIND.match(stripped)
    if not match:
        return None, None
    raw_subject = match.group(1).strip()
    # "all of me movie" should not become a one-film "me" collection.
    if _false_of_singleton(raw_subject):
        return None, None
    return (_normalize_set_name(raw_subject), "movie")


def _false_of_singleton(raw_subject: str) -> bool:
    """True when a set regex captured 'of <one word>' from 'all of <title> …'."""
    if not re.match(r"^of\s+", raw_subject.strip(), flags=re.IGNORECASE):
        return False
    cleaned = _normalize_set_name(raw_subject)
    return bool(cleaned and len(cleaned.split()) < 2)


def _normalize_set_name(subject: str) -> str | None:
    text = subject.strip()
    # Defensive: SET_SHOW_KIND can still capture a leading "of" on odd phrasing.
    text = re.sub(r"^of\s+", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\bstories\b", "story", text, flags=re.IGNORECASE)
    text = text.strip(" -")
    return text or None


def _explicit_kind(text: str) -> str | None:
    match = LEADING_KIND.match(text)
    if match:
        return _kind_label(match.group(1))
    match = TRAILING_MOVIE.search(text)
    if match:
        return "movie"
    match = TRAILING_SHOW.search(text)
    if match:
        return "show"
    return None


def _kind_label(word: str) -> str:
    token = re.sub(r"\s+", " ", word.strip().lower())
    if token in {"movie", "film"}:
        return "movie"
    return "show"


# Release-name tokens that mark adult / porn torrents. Used to keep XXX results
# out of the Plex queue even when a short title token would otherwise match.
# Do not include bare "xxx" — that is also the Vin Diesel film title.
ADULT_RELEASE_MARKERS = frozenset({
    "porn", "porno", "brazzers", "onlyfans", "xhamster", "pornhub",
    "xnxx", "xvideos", "jav", "hentai", "creampie", "blowjob", "handjob",
    "pussy", "cock", "cunt", "milf", "nsfw", "rule34", "adults",
})
_ADULT_RELEASE_PHRASE = re.compile(
    r"(?i)\b(?:"
    r"i\s+showed\s+my|"
    r"shows?\s+her\s+pussy|"
    # Require a separator so theatrical Stepmom / Stepfather are not flagged.
    r"step[\s\-._]+(?:mom|mother|dad|father|sister|brother)|"
    r"only\s*fans"
    r")\b"
)
_ADULT_XXX_TAG = re.compile(
    r"(?:^|[\s.\-_\[\(])xxx(?:$|[\s.\-_\]\)])",
    re.IGNORECASE,
)
# Exact Vin Diesel titles after tokenize (articles like "the" already dropped).
_DIESEL_XXX_TITLES = {
    ("xxx",),
    ("xxx", "state", "of", "union"),
    ("xxx", "return", "of", "xander", "cage"),
}
_EDITION_JUNK = frozenset({
    "remastered", "hybrid", "special", "edition", "hd", "restored", "criterion",
})


def is_adult_release(name: str) -> bool:
    """True when a torrent/file name looks like adult content, not a normal title."""
    if not name or not str(name).strip():
        return False
    if _ADULT_RELEASE_PHRASE.search(name):
        return True
    for token in tokenize(name):
        if token in ADULT_RELEASE_MARKERS:
            return True
    lowered = re.sub(r"[^a-z0-9]+", " ", name.lower())
    if any(marker in lowered.split() for marker in ADULT_RELEASE_MARKERS):
        return True
    # Bare .XXX. / [XXX] tags are adult unless the title *is* the Vin Diesel film.
    if _ADULT_XXX_TAG.search(name):
        words = tuple(word for word in tokenize(name) if not is_year(word))
        if _is_diesel_xxx_title(words):
            return False
        return True
    return False


def _is_diesel_xxx_title(words: tuple[str, ...]) -> bool:
    if not words or words[0] != "xxx":
        return False
    if words in _DIESEL_XXX_TITLES:
        return True
    for title in _DIESEL_XXX_TITLES:
        if len(title) > 1 and words[: len(title)] == title:
            return True
    # Bare xXx plus remastered/hybrid-style leftovers only.
    rest = words[1:]
    return bool(rest) and all(word in _EDITION_JUNK or word in TAGS for word in rest)


def phrase_match(query_tokens: tuple[str, ...] | list[str], title_words: list[str]) -> bool:
    """True when the query is the whole title, or a franchise prefix sits in front of it.

    Words after the query are a different work ("matrix" does not match
    "matrix reloaded"). A leading franchise does match for multi-word queries
    ("force awakens" matches "star wars the force awakens").

    A single-token query must be the entire title. Otherwise "boy" would match
    "Little Big Boy" or "Delivery Boy".
    """
    words = [word for word in title_words if not is_year(word)]
    query = [word for word in query_tokens if not is_year(word)]
    if not query:
        # Film titles that *are* a year ("2012"): match the leading year token.
        # Scene names may still carry the theatrical year after the title year
        # ("2012.2009.1080p") when cleaned_title was bypassed.
        years = [word for word in query_tokens if is_year(word)]
        title_years = [word for word in title_words if is_year(word)]
        return (
            len(years) == 1
            and not words
            and bool(title_years)
            and years[0] == title_years[0]
        )
    if len(query) > len(words):
        return False
    width = len(query)
    # One word is too weak to treat as a franchise suffix.
    if width == 1:
        return words == query
    for start in range(len(words) - width + 1):
        if words[start:start + width] == query and not words[start + width:]:
            return True
    return False


def franchise_match(query_tokens: tuple[str, ...] | list[str], title_words: list[str]) -> bool:
    """True when the title starts with the query and may continue with a sequel."""
    words = [word for word in title_words if not is_year(word)]
    query = [word for word in query_tokens if not is_year(word)]
    if not query or len(query) > len(words):
        return False
    return words[:len(query)] == list(query)
