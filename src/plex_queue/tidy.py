from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import sqlite3
import stat
from dataclasses import asdict, dataclass
from pathlib import Path

from plex_queue.models import Copy
from plex_queue.place import (
    Label,
    cleaned_title,
    confined,
    gb,
    is_sample_or_trailer,
    movie_folder,
    safe_filename,
    safe_name,
    survey,
    under_roots,
)
from plex_queue.plexdb import read_plex
from plex_queue import sidecars
from plex_queue.plexscan import load_sections, section_id
from plex_queue.sidecars import (
    MEDIA_EXTENSIONS,
    carry_subtitles,
    holds_root,
    inventory,
    is_link_or_junction,
    plan_carry,
    settle_folder,
    sibling_video_stems,
    stem_subtitles,
)
from plex_queue.titles import (
    RESOLUTION_NUMBERS,
    Request,
    TAGS,
    YEAR,
    parse_request,
    tokenize,
    video_height,
)
from plex_queue.upgrades import (
    RECYCLE_BIN,
    move_to_trash,
    path_key,
    plex_parts_by_item,
)

_EXTRA_DIR_NAMES = frozenset({
    "extras", "extra", "bonus", "bonuses", "featurettes", "featurette",
    "interviews", "interview", "trailers", "trailer", "samples", "sample",
    "deleted scenes", "deleted_scenes", "behind the scenes", "behind_the_scenes",
})
_EXTRA_NAME_MARKERS = (
    "post-show", "after-show", "aftershow", "talking.", "deleted scene",
    "bonus scene", "behind the scenes", "featurette",
)

log = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".m2ts"}

PRIORITY = {
    "trash": 1,
    "scan": 2,
    "move": 3,
    "rename": 4,
    "leftover": 5,
    "report": 6,
}

BUCKET_ORDER = (
    "kids_movies",
    "kids_shows",
    "anime_movies",
    "anime_shows",
    "christmas",
    "documentary",
    "standup",
    "workouts",
    "movies",
    "shows",
)

# Intentional specialized shelves — never pull files off them. Plex genres are
# noisy (White Christmas → family/kids while it belongs on the Christmas shelf;
# Dragon Ball Z / Malcolm already live on anime/kids). Only propose moves
# *into* these buckets from generic movies/shows.
_SPECIALIZED_BUCKETS = frozenset({
    "kids_movies",
    "kids_shows",
    "anime_movies",
    "anime_shows",
    "christmas",
    "documentary",
    "standup",
    "workouts",
})

# Show trees keep featurettes/extras/holiday episodes. Plex often tags those
# clips as movies or holiday, which must not rip them into Movies/Christmas.
_SHOW_FAMILY = frozenset({"shows", "kids_shows", "anime_shows"})
_KIDS_EXPLICIT = frozenset({"kids", "children"})

# Word-boundary checks so "Movies" is not treated as kids ("kid" ⊂ "movies").
_KIDS = re.compile(r"\bkids?\b|\bchildren\b", re.IGNORECASE)
_ANIME = re.compile(r"\banime\b", re.IGNORECASE)
_CHRISTMAS = re.compile(r"\bchristmas\b|\bholiday\b", re.IGNORECASE)
_DOC = re.compile(r"\bdocumentar\w*\b", re.IGNORECASE)
_STANDUP = re.compile(r"\bstand[\s-]?up\b|\bstandup\b", re.IGNORECASE)
# "Stand Up to Cancer" etc. — charity/event films, not the Standup shelf.
_STANDUP_CHARITY = re.compile(r"\bstand[\s-]?up\s+to\b", re.IGNORECASE)
_WORKOUT = re.compile(r"\bworkout\w*\b|\bfitness\b", re.IGNORECASE)
_PWNAGE = re.compile(r"\bpwnage\b", re.IGNORECASE)
# Optional trailing digits so Movies2 / Shows4 / Kids Movies2 still match.
_MOVIE = re.compile(r"\bmovies?\d*\b", re.IGNORECASE)
_SHOW = re.compile(r"\bshows?\d*\b", re.IGNORECASE)

# Plex content ratings that belong on the adult Movies/Shows shelves.
_ADULT_RATINGS = frozenset({
    "pg-13", "pg13", "r", "nc-17", "nc17", "tv-14", "tv14", "tv-ma", "tvma",
    "m", "ma", "18", "18+", "17+",
})
# Little-kid ratings → kids shelf even without Animation genre.
_KIDS_RATINGS = frozenset({
    "g", "tv-y", "tvy", "tv-g", "tvg", "tv-y7", "tvy7", "tv-y7-fv",
})
# Live-action PG+Family is kids only when these "adult drama" genres are absent
# (Minecraft / Super Mario yes; Finding Neverland / Center Stage no).
_NOT_LIVEACTION_KIDS = frozenset({
    "drama", "romance", "biography", "thriller", "horror", "crime", "war",
    "western", "history",
})

GENRE_BUCKETS = {
    "anime": "anime",
    "animation": None,  # alone is not enough; kids handled separately
    "children": "kids",
    "family": "kids",
    "kids": "kids",
    "documentary": "documentary",
    "stand-up": "standup",
    "standup": "standup",
    "stand up": "standup",
    "comedy": None,
    "holiday": "christmas",
    "christmas": "christmas",
    "fitness": "workouts",
    "sport": None,
    "workout": "workouts",
}

_STANDUP_TAGS = frozenset({"stand-up", "standup", "stand up"})
_CHRISTMAS_TAGS = frozenset({"holiday", "christmas"})
_DOC_TAGS = frozenset({"documentary"})
_WORKOUT_TAGS = frozenset({"fitness", "workout", "workouts"})
# Strict person standup title: optional honorific + First Last: Special.
# Allow initials/abbreviations (Louis C.K., Ms. Pat). Never match franchises
# like "Star Wars: …" / "Men in Black: …" via the denylist below.
_STANDUP_SPECIAL = re.compile(
    # "Dr Jason Leong: …" / "Ms. Pat: …"
    r"^(?:dr\.?|ms\.?|mr\.?|mrs\.?)\s+"
    r"[a-z][a-z'’.]*(?:\s+[a-z][a-z'’.]*){1,2}:\s+\S"
    # Exactly "First Last: …" (Louis C.K. ok). Not "American Pie Presents: …".
    r"|^(?!the\b|a\b|an\b)[a-z][a-z'’.]*\s+[a-z][a-z'’.]*:\s+\S",
    re.IGNORECASE,
)
_NOT_STANDUP_TITLE = re.compile(
    r"^(?:"
    r"south park|star wars|star trek|american pie|austin powers|men in black|"
    r"guardians of|pirates of|history of|book club|police academy|walk hard|"
    r"ace ventura|bridget jones|impractical jokers|absolutely fabulous|"
    r"another gay|playing with|puppet master|operation fortune|quantum leap|"
    r"resident evil|mission impossible|fast and furious|john wick|"
    r"airplane|robin hood|lost boys|jackass|mr\.?\s*monk|behind the mask|"
    r"to all the boys|pathological"
    r")\b"
    # Narrative features that share "Comedian: Title" / comedian-prefix naming.
    r"|\b(?:"
    r"good morning,?\s*vietnam|top five|mrs\.?\s*doubtfire|patch adams|"
    r"the birdcage|death to smoochy|one hour photo|night at the museum|"
    r"world'?s greatest dad|license to wed|father'?s day|rv|boulevard|"
    r"absolute power|august rush|bicentennial man|"
    r"what dreams may come|popeye|cadillac man|the fisher king|"
    r"awakenings|dead poets|good will hunting|insomnia|"
    # Bio docs / award ceremonies — not standup specials.
    r"come inside my mind|mark twain prize|kennedy center|"
    # Comedian-led narrative features (colon-free recovery must not keep these).
    r"ride along|beverly hills cop|nutty professor|doctor dolittle|"
    r"the holy man|bowfinger|showtime|meet dave|tower heist|dreamgirls"
    r")\b"
    r"|\b(?:the\s+)?movie\b|\bsequel\b|\bvol\.?\b|\bvolume\b|\bepisode\b|"
    r"\bpart\s+\d\b",
    re.IGNORECASE,
)
_EPISODEISH_TITLE = re.compile(
    r"(?i)\bS\d{1,2}(?:E\d{1,3}|EX\w*|M\d+)\b|"
    r"\bgag reel\b|\bsizzle reel\b|\bdeleted scenes?\b|"
    r"\binside the episode\b|\bcharacter retrospectives?\b"
)
_MISPLACED_DETAIL = re.compile(
    r"Misplaced in ([^;]+); move to ([^.]+)",
    re.IGNORECASE,
)
# Release-group clutter in a folder name — the only in-place rename we propose.
_RELEASE_FOLDER_JUNK = re.compile(
    r"(?i)(?:"
    r"[\[({][^\[\](){}]{0,40}\b(?:1080p|720p|2160p|480p|4k|webrip|web-?dl|bluray|"
    r"bdrip|dvdrip|hdtv|yts\.?mx|yts\.?am|yify|rarbg|x264|x265|hevc|10bit|"
    r"aac|dts|truehd|atmos|remux|proper|repack|reenc|amzn|nf|hulu)\b"
    r"|"
    r"\b(?:1080p|720p|2160p|webrip|web-?dl|bluray|yts|yify|rarbg|reenc)\b"
    r")"
)
# Prefer keeping "This Is 40 (2012)" / "Rush Hour 3 (2007)" when stripping junk.
_TITLE_YEAR_HEAD = re.compile(
    r"^(?P<head>.+?\(\d{4}\))"
    r"(?P<junk>\s*[\[({].*)$",
    re.IGNORECASE,
)
_COLLECTION_PACK = re.compile(
    r"(?i)\b(?:complete|collection|trilogy|quadrilogy|filmography|anthology)\b"
    r"|\d{4}\s*[-–]\s*\d{4}"
)
# Extra release tokens cleaned_title may leave on dotted folder names.
_LAYOUT_EXTRA_TAGS = frozenset({
    "remastered", "restored", "criterion", "hybrid", "readnfo", "nfo",
    "tgx", "publichd", "galaxyrg", "judas", "tigole", "mpc", "bokutox",
    "reenc", "deejayahmed",
})


@dataclass(frozen=True)
class Action:
    id: str
    kind: str
    priority: int
    title: str
    detail: str
    source: str | None = None
    dest: str | None = None
    keep: str | None = None
    status: str = "pending"
    bucket: str | None = None
    confidence: str = "plex"  # plex = same metadata item; weak = title heuristic
    keep_height: int | None = None
    source_height: int | None = None
    # leftover rows: (old video path, current video path) per moved video.
    pairs: tuple[tuple[str, str], ...] = ()
    solo: bool = False

    def as_row(self) -> dict:
        row = asdict(self)
        if not self.pairs:
            row.pop("pairs")
        if not self.solo:
            row.pop("solo")
        return row


def action_id(*parts: object) -> str:
    raw = "|".join(str(part or "") for part in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]


def derive_buckets(
    roots: list[Path] | tuple[Path, ...],
    movie_dirs: list[Path] | tuple[Path, ...] = (),
    show_dirs: list[Path] | tuple[Path, ...] = (),
    explicit: dict | None = None,
) -> dict[str, tuple[Path, ...]]:
    """Build tidy destination buckets from config or root leaf names."""
    buckets: dict[str, list[Path]] = {name: [] for name in BUCKET_ORDER}
    if explicit:
        for name, values in explicit.items():
            key = str(name).strip().lower()
            if key not in buckets:
                continue
            buckets[key] = [Path(item) for item in values]
        # Always keep import destinations available unless the owner overrode them.
        if not buckets["movies"]:
            buckets["movies"] = [Path(path) for path in movie_dirs]
        if not buckets["shows"]:
            buckets["shows"] = [Path(path) for path in show_dirs]
        return {key: tuple(_unique(paths)) for key, paths in buckets.items() if paths}

    for path in movie_dirs:
        buckets["movies"].append(Path(path))
    for path in show_dirs:
        buckets["shows"].append(Path(path))

    for root in roots:
        path = Path(root)
        name = str(path)
        leaf = path.name
        if _PWNAGE.search(name):
            continue
        if _ANIME.search(name):
            if _MOVIE.search(leaf) or _MOVIE.search(name):
                buckets["anime_movies"].append(path)
            else:
                buckets["anime_shows"].append(path)
            continue
        if _KIDS.search(name):
            if _MOVIE.search(leaf) or _MOVIE.search(name):
                buckets["kids_movies"].append(path)
            else:
                buckets["kids_shows"].append(path)
            continue
        if _CHRISTMAS.search(name):
            buckets["christmas"].append(path)
            continue
        if _DOC.search(name):
            buckets["documentary"].append(path)
            continue
        if _STANDUP.search(name):
            buckets["standup"].append(path)
            continue
        if _WORKOUT.search(name):
            buckets["workouts"].append(path)
            continue
        special = bool(
            _KIDS.search(name)
            or _ANIME.search(name)
            or _CHRISTMAS.search(name)
            or _DOC.search(name)
            or _STANDUP.search(name)
            or _WORKOUT.search(name)
        )
        if _MOVIE.search(leaf) and path not in buckets["movies"] and not special:
            buckets["movies"].append(path)
        elif _SHOW.search(leaf) and path not in buckets["shows"] and not special:
            buckets["shows"].append(path)
    return {key: tuple(_unique(paths)) for key, paths in buckets.items() if paths}


def bucket_of(path: Path | str, buckets: dict[str, tuple[Path, ...]]) -> str | None:
    target = Path(path)
    best: tuple[str, int] | None = None
    for name, roots in buckets.items():
        for root in roots:
            if confined(target, root):
                length = len(str(root.resolve())) if root.exists() else len(str(root))
                if best is None or length > best[1]:
                    best = (name, length)
    return None if best is None else best[0]


_KIDS_SHELF = re.compile(r"\bkids\b|\bchildren\b", re.IGNORECASE)
# Strong Christmas cues in a movie title/release. Bare "holiday" is omitted on
# purpose ("Roman Holiday"). Ambiguous names without these cues (Spirited,
# Better Watch Out) still rely on Plex's Holiday genre for tidy moves.
_CHRISTMAS_TITLE = re.compile(
    r"\b(?:"
    r"christmas|xmas|santa|santas?|claus|scrooge|grinch|krampus|"
    r"nutcracker|nativity|frosty|rudolph|klaus|"
    r"jingle(?:\s+all\s+the\s+way)?|"
    r"polar\s+express|home\s+alone|wonderful\s+life|"
    r"miracle\s+on\s+34|nightmare\s+before\s+christmas"
    r")\b"
    # Whole-word "elf" only (the 2003 film); not "Elves" horror, not "shelf".
    r"|(?<![a-z])elf(?![a-z])",
    re.IGNORECASE,
)
# Whole-title allowlist after stripping year/tags. "Spirited Away" stays out.
_CHRISTMAS_EXACT = frozenset({
    "spirited",
    "better watch out",
    "the holiday",
    "love actually",
    "the family stone",
    "elf",
    "klaus",
})


def _title_core(text: str) -> str:
    """Lowercase title words with year/release tags removed."""
    work = re.sub(r"[._]+", " ", text or "")
    work = YEAR.sub(" ", work)
    work = re.sub(r"\[[^\]]*\]", " ", work)
    work = re.sub(r"\{[^}]*\}", " ", work)
    kept = []
    for word in work.split():
        token = word.strip(" -()[]")
        if not token:
            continue
        lower = token.lower()
        if lower in TAGS or lower in RESOLUTION_NUMBERS:
            continue
        kept.append(lower)
    return " ".join(kept)


def christmas_title(text: str) -> bool:
    """True when a movie title/release name clearly signals Christmas."""
    blob = text or ""
    if _CHRISTMAS_TITLE.search(blob):
        return True
    core = _title_core(blob)
    # Exact core only — "spirited" matches Spirited, not Spirited Away.
    return bool(core) and core in _CHRISTMAS_EXACT


def shelf_hint(text: str, *, kind: str) -> str | None:
    """Shelf implied by the title or release name, with no Plex genres.

    Singular "kid" is ignored ("The Kid" is a movie). "Holiday" is ignored
    ("Roman Holiday" is not a Christmas film). Person-name standup specials
    ("George Carlin: …", known comedians) route to standup without Plex genres;
    franchise denylists keep Star Wars / Men in Black out.
    """
    blob = text or ""
    show = kind == "show"
    if _STANDUP.search(blob) and not _STANDUP_CHARITY.search(blob):
        return "standup"
    if not show and _looks_like_standup_special(blob):
        return "standup"
    if _ANIME.search(blob):
        return "anime_shows" if show else "anime_movies"
    if _KIDS_SHELF.search(blob):
        return "kids_shows" if show else "kids_movies"
    if not show and christmas_title(blob):
        return "christmas"
    if _DOC.search(blob):
        return "documentary"
    if _WORKOUT.search(blob):
        return "workouts"
    return None


def import_dirs(
    label: Label,
    download_name: str = "",
    *,
    movie_dirs,
    show_dirs,
    buckets: dict[str, tuple[Path, ...]] | None = None,
    library=None,
    replace_path: str | None = None,
) -> tuple[list[Path], str]:
    """Destination roots for one finished download, and a short shelf name.

    Order: the shelf of the file being replaced, then a shelf every existing
    copy already shares, then an explicit word in the title or release name.
    Otherwise the generic movie or show drives.
    """
    fallback = [Path(path) for path in (movie_dirs if label.kind == "movie" else show_dirs)]
    fallback_name = "movie" if label.kind == "movie" else "show"
    shelves = buckets or {}
    shelf = _import_shelf(
        label, download_name, shelves, library, replace_path,
    )
    roots = [Path(path) for path in (shelves.get(shelf) or ())] if shelf else []
    if roots:
        return roots, shelf.replace("_", " ")
    return fallback, fallback_name


def _import_shelf(label, download_name, buckets, library, replace_path) -> str | None:
    if replace_path:
        found = bucket_of(replace_path, buckets)
        if found and (buckets.get(found) or ()):
            return found
    if library is not None and buckets:
        if not getattr(library, "loaded", False):
            # Plex index only. A full drive walk here would stall the import cycle.
            try:
                library.ensure_fresh(include_disk=False)
            except (OSError, sqlite3.Error):
                log.warning("tidy._import_shelf: handled (OSError, sqlite3.Error)", exc_info=True)
                library = None
        if library is not None and getattr(library, "loaded", False):
            found = _shelf_from_library(label, library, buckets)
            if found and (buckets.get(found) or ()):
                return found
    hint = shelf_hint(f"{label.title} {download_name}", kind=label.kind)
    if hint and (buckets.get(hint) or ()):
        return hint
    return None


def _shelf_from_library(label, library, buckets) -> str | None:
    title = cleaned_title(label.title) or label.title
    tokens = tuple(tokenize(title))
    if not tokens:
        return None
    request = Request(
        title,
        tokens,
        label.year if label.kind == "movie" else None,
        None,
        None,
        label.kind,
    )
    try:
        copies = library.find_if_loaded(request)
    except (OSError, sqlite3.Error):
        log.warning("tidy._shelf_from_library: handled (OSError, sqlite3.Error)", exc_info=True)
        return None
    found = []
    for copy in copies:
        name = bucket_of(copy.path, buckets)
        if name:
            found.append(name)
    unique = set(found)
    if len(unique) == 1:
        return unique.pop()
    return None


def normalize_content_rating(value: str | None) -> str:
    """Lowercase Plex content rating with spaces/punctuation stripped lightly."""
    text = (value or "").strip().lower()
    if not text:
        return ""
    text = text.replace(" ", "")
    return text


def is_adult_rating(value: str | None) -> bool:
    """True for PG-13 / R / TV-MA style ratings that must leave kids shelves."""
    return normalize_content_rating(value) in _ADULT_RATINGS


def is_kids_rating(value: str | None) -> bool:
    """True for G / TV-Y / TV-G / TV-Y7."""
    return normalize_content_rating(value) in _KIDS_RATINGS


def _kids_from_genres_and_rating(
    tags: set[str],
    content_rating: str | None,
    *,
    episode: bool,
) -> str | None:
    """Kids shelf decision shared by classify_copy.

    Settled rules:
    - PG-13 / R / TV-14 / TV-MA never land on kids (poster can look kid-friendly).
    - Explicit kids/children, or family+animation → kids.
    - Movies: G/TV-G/TV-Y only with family, animation, or kids tags (bare G
      keeps Gone with the Wind on Movies).
    - Shows: only TV-Y / TV-Y7 from rating (bare TV-G pulls cooking shows /
      All in the Family); otherwise need kids/children or family+animation.
    - Movies: PG + family, without drama/romance/crime/… → kids (Minecraft;
      not Finding Neverland). PG alone never kids for TV episodes.
    """
    if is_adult_rating(content_rating):
        return None
    rating = normalize_content_rating(content_rating)
    kids = False
    if tags & _KIDS_EXPLICIT or ("family" in tags and "animation" in tags):
        kids = True
    elif episode:
        # Preschool TV ratings only — not TV-G sitcoms / food TV.
        if rating in {"tv-y", "tvy", "tv-y7", "tvy7", "tv-y7-fv"}:
            kids = True
    else:
        # Bare G is too broad for movies (Gone with the Wind, North by
        # Northwest). Require family/animation/kids tags with the rating.
        if is_kids_rating(content_rating) and (
            tags & _KIDS_EXPLICIT
            or "family" in tags
            or "animation" in tags
        ):
            kids = True
        elif (
            rating == "pg"
            and "family" in tags
            and not (tags & _NOT_LIVEACTION_KIDS)
        ):
            kids = True
    if not kids:
        return None
    return "kids_shows" if episode else "kids_movies"


def classify_copy(
    copy: Copy,
    genres: set[str] | None = None,
    *,
    content_rating: str | None = None,
) -> str | None:
    """Return a bucket family hint: kids/anime/christmas/documentary/standup/workouts/movies/shows."""
    tags = {tag.lower() for tag in (genres or set())}
    episode = copy.kind == "episode" or copy.season is not None
    title = " ".join(
        part for part in [(copy.show or ""), copy.title] if part
    ).lower()

    # Fixed priority — Plex often tags standup specials as Documentary (+ Comedy).
    if tags & _STANDUP_TAGS:
        return "standup"
    # Title-shaped specials (First Last: … / known comedians) without waiting
    # on Plex genres. Franchise denylist keeps Star Wars / MIB out.
    if not episode and _looks_like_standup_special(title):
        return "standup"
    if "anime" in tags:
        return "anime_shows" if episode else "anime_movies"
    kids_bucket = _kids_from_genres_and_rating(
        tags, content_rating, episode=episode,
    )
    if kids_bucket:
        return kids_bucket
    # Holiday genre on movies only; never from bare "holiday" in a title
    # (Roman Holiday is a romance, not Christmas). Title cues cover Bad Santa /
    # Jingle All the Way without waiting on Plex genres.
    if not episode and (tags & _CHRISTMAS_TAGS or christmas_title(title)):
        return "christmas"
    if tags & _DOC_TAGS:
        return "documentary"
    if tags & _WORKOUT_TAGS or "workout" in title or "fitness" in title:
        return "workouts"
    # Episode/extra-shaped titles sitting in a movie library.
    if not episode and _EPISODEISH_TITLE.search(title):
        return "shows"
    if episode:
        return "shows"
    if copy.kind == "movie":
        return "movies"
    # Disk-only files: season token ⇒ show, else movie.
    if copy.season:
        return "shows"
    return "movies"


def expected_path(copy: Copy, root: Path) -> Path | None:
    path = Path(copy.path)
    name = safe_filename(path.name)
    if copy.kind == "episode" or (copy.season is not None and copy.show):
        show = _episode_show_name(copy, path)
        if copy.season is None or not show:
            return None
        folder = root / show / f"Season {int(copy.season):02d}"
        if copy.episode:
            return folder / f"{show} S{int(copy.season):02d}E{int(copy.episode):02d}{path.suffix.lower()}"
        return folder / name
    return root / _movie_folder_name(copy, path) / name


def _movie_folder_name(copy: Copy, path: Path) -> str:
    """``Title (Year)`` keeping Plex's title (sequel digits, "The Movie", "Vol. 2").

    The request cleaner is only for release-style names; on a clean Plex title
    it strips words that belong to the title.
    """
    raw = (copy.title or "").strip()
    if copy.kind == "movie" and raw and not _title_looks_like_release(raw):
        title = raw
    else:
        title = cleaned_title(raw) or raw or path.stem
    return movie_folder(Label("movie", title, copy.year))


def _episode_show_name(copy: Copy, path: Path) -> str | None:
    """Prefer filename text before SxxExx so episode titles never become show folders.

    Returns None when no trustworthy show label is available (skip the move).
    """
    from plex_queue.titles import is_release_only_label, title_before_season

    stem_show = title_before_season(path.stem)
    if stem_show and not is_release_only_label(stem_show):
        cleaned = cleaned_title(stem_show) or ""
        if cleaned and not is_release_only_label(cleaned):
            return safe_name(cleaned)
    raw = copy.show or copy.title or ""
    if not raw or raw.casefold() == "unknown show" or is_release_only_label(raw):
        return None
    cleaned = cleaned_title(raw) or raw
    if not cleaned or cleaned.casefold() == "unknown show" or is_release_only_label(cleaned):
        return None
    return safe_name(cleaned)


def audit(
    copies: list[Copy],
    *,
    plex_db: Path | None,
    buckets: dict[str, tuple[Path, ...]],
    roots: list[Path] | tuple[Path, ...],
    upgrade_paths: set[str] | None = None,
    free_of=None,
    margin: int = 0,
    prior_moves: list[dict] | None = None,
) -> tuple[list[Action], list[str]]:
    """Scan copies and return proposed actions + space summary notes.

    ``prior_moves`` is the done move/rename/trash history: undo-move recovery,
    clipped-title repair and leftover-folder cleanup all read it.
    """
    notes: list[str] = []
    actions: list[Action] = []
    upgrade_paths = {path_key(path) for path in (upgrade_paths or set())}
    plex_known = _plex_known_paths(plex_db)
    genres_by_path: dict[str, set[str]] = {}
    ratings_by_path: dict[str, str] = {}
    if plex_db:
        genres_by_path, ratings_by_path = _plex_genres_and_ratings(plex_db)
    sections = []
    if plex_db and plex_db.exists():
        try:
            sections = load_sections(plex_db)
        except (OSError, sqlite3.Error):
            log.warning("could not read Plex section locations", exc_info=True)
            sections = []

    actions.extend(
        _duplicate_actions(copies, plex_db, buckets, upgrade_paths)
    )
    actions.extend(_orphan_actions(copies, plex_known, sections, roots))
    recovered = _recovery_actions(
        copies, buckets, prior_moves or (), free_of, margin,
        ratings_by_path=ratings_by_path,
    )
    actions.extend(recovered)
    recovered_keys = {path_key(action.source) for action in recovered if action.source}
    actions.extend(
        _misplaced_actions(
            copies, buckets, genres_by_path, free_of, margin,
            skip_paths=recovered_keys,
            ratings_by_path=ratings_by_path,
        )
    )
    actions.extend(_layout_actions(copies, buckets))
    actions.extend(_title_repair_actions(copies, buckets, prior_moves or ()))
    actions.extend(_leftover_actions(copies, prior_moves or (), roots))
    notes.extend(_space_notes(buckets, free_of))

    # Deduplicate by id; prefer lower priority number already sorted later.
    by_id: dict[str, Action] = {}
    for action in actions:
        by_id.setdefault(action.id, action)
    # If a file will move buckets, drop same-source layout renames (stale otherwise).
    moving = {
        path_key(action.source)
        for action in by_id.values()
        if action.kind == "move" and action.source
    }
    if moving:
        by_id = {
            key: action
            for key, action in by_id.items()
            if not (
                action.kind == "rename"
                and action.source
                and path_key(action.source) in moving
            )
        }
    ordered = sorted(by_id.values(), key=lambda row: (row.priority, row.id))
    return ordered, notes


def apply_action(
    row: dict,
    *,
    roots: list[Path] | tuple[Path, ...],
    trash_dir: Path | None,
    plex=None,
    library=None,
    free_of=None,
    margin: int = 0,
    recycle: bool | None = None,
    upgrade_paths: set[str] | None = None,
) -> str:
    """Apply one pending tidy action. Returns a user-facing message."""
    kind = str(row.get("kind") or "")
    if kind == "trash":
        return _apply_trash(
            row,
            roots,
            trash_dir,
            plex,
            library,
            recycle=recycle,
            upgrade_paths=upgrade_paths,
        )
    if kind == "scan":
        return _apply_scan(row, plex, roots)
    if kind in {"move", "rename"}:
        return _apply_move(
            row, roots, plex, library, free_of, margin,
            trash_dir=trash_dir, recycle=recycle,
        )
    if kind == "leftover":
        return _apply_leftover(row, roots, plex, trash_dir, recycle=recycle)
    if kind == "report":
        return str(row.get("detail") or row.get("title") or "Report only.")
    return f"Unknown tidy action kind: {kind}"


def format_report(
    actions: list[dict] | list[Action],
    *,
    notes: list[str] | None = None,
    audited_at: str | None = None,
    limit: int = 40,
) -> str:
    rows = [
        action.as_row() if isinstance(action, Action) else dict(action)
        for action in actions
    ]
    pending = [
        row for row in rows
        if row.get("status", "pending") in {"pending", "blocked"}
    ]
    pending.sort(key=lambda row: (int(row.get("priority") or 99), str(row.get("id"))))
    if not pending and not notes:
        stamp = f" (audited {audited_at})" if audited_at else ""
        return f"Library looks tidy{stamp}. No pending actions."
    lines = []
    if audited_at:
        lines.append(f"Tidy audit {audited_at}")
    counts: dict[str, int] = {}
    for row in pending:
        if row.get("status") != "pending":
            continue
        counts[str(row.get("kind"))] = counts.get(str(row.get("kind")), 0) + 1
    if counts:
        summary = ", ".join(
            f"{count} {kind}"
            for kind, count in sorted(
                counts.items(), key=lambda item: PRIORITY.get(item[0], 99),
            )
        )
        lines.append(f"Pending: {summary}")
    blocked = sum(1 for row in pending if row.get("status") == "blocked")
    if blocked:
        lines.append(f"Blocked/report-only: {blocked}")
    lines.append(
        "Owner commands: /tidy apply <id>   /tidy skip <id>\n"
        "/tidy list moves   /tidy list renames 41-80   /tidy list dupes|weak\n"
        "/tidy apply dupes   /tidy apply weak 20   /tidy orphans   /tidy last\n"
        "/tidy apply renames 50   /tidy apply moves 1-20\n"
        "/tidy list leftovers   /tidy apply leftovers 50\n"
        "/tidy apply renames 1,5,9   /tidy skip renames all\n"
        "Selectors: 50 | 1-100 | 1:50 | 1,5,987 | s01 | s01:05 | s01e03 | all"
    )
    shown = pending[:limit]
    for index, row in enumerate(shown, start=1):
        lines.append(_action_line(row, index=index))
    extra = len(pending) - len(shown)
    if extra > 0:
        # Break down the hidden tail so "24710 more" is not mistaken for more moves.
        rest = pending[limit:]
        rest_counts: dict[str, int] = {}
        blocked_rest = 0
        for row in rest:
            if row.get("status") == "blocked":
                blocked_rest += 1
                continue
            kind = str(row.get("kind") or "?")
            rest_counts[kind] = rest_counts.get(kind, 0) + 1
        parts = [
            f"{count} {kind}"
            for kind, count in sorted(
                rest_counts.items(), key=lambda item: PRIORITY.get(item[0], 99),
            )
        ]
        if blocked_rest:
            parts.append(f"{blocked_rest} blocked")
        detail = ", ".join(parts) if parts else "actions"
        lines.append(
            f"…and {extra} more ({detail}; showing first {limit}). "
            "Browse with matching apply indexes: "
            "/tidy list moves   /tidy list renames 41-80   /tidy list dupes"
        )
    if notes:
        lines.append("")
        lines.extend(notes)
    return "\n".join(lines)


def format_kind_report(
    actions: list[dict] | list[Action],
    *,
    kind_label: str,
    audited_at: str | None = None,
    limit: int = 40,
    total: int | None = None,
    selector: str = "",
    indexes: list[int] | None = None,
) -> str:
    """Number pending rows in list order (same 1-based indexes as apply)."""
    rows = [
        action.as_row() if isinstance(action, Action) else dict(action)
        for action in actions
    ]
    label = str(kind_label or "actions").strip() or "actions"
    apply_token = label.split()[0]
    shown_total = int(total) if total is not None else len(rows)
    if not rows:
        stamp = f" (audited {audited_at})" if audited_at else ""
        return f"No pending {label}{stamp}."
    lines = []
    if audited_at:
        lines.append(f"Tidy audit {audited_at}")
    scope = f" ({selector})" if selector else ""
    lines.append(f"Pending {label}{scope}: {shown_total}")
    lines.append(
        f"Indexes match /tidy apply {apply_token} <selector>. "
        f"Example: /tidy apply {apply_token} 1-20"
    )
    page = rows[:limit]
    for offset, row in enumerate(page):
        if indexes is not None and offset < len(indexes):
            index = int(indexes[offset])
        else:
            index = offset + 1
        lines.append(_action_line(row, index=index))
    if len(rows) > limit:
        lines.append(
            f"…showing first {limit} of {len(rows)} in this page. "
            f"Try /tidy list {apply_token} 41-80"
        )
    elif shown_total > len(rows):
        lines.append(
            f"…showing {len(rows)} of {shown_total}. "
            f"Pass a selector to page, e.g. /tidy list {apply_token} 41-80"
        )
    return "\n".join(lines)


def _action_line(row: dict, index: int | None = None) -> str:
    kind = row.get("kind")
    aid = row.get("id")
    title = row.get("title") or ""
    detail = row.get("detail") or ""
    source = row.get("source") or ""
    keep = row.get("keep") or ""
    dest = row.get("dest") or ""
    confidence = row.get("confidence") or ""
    prefix = f"#{index} " if index is not None else ""
    weak = " weak" if confidence == "weak" else ""
    bits = [f"{prefix}id {aid}  [{kind}{weak}]  {title}", f"  {detail}"]
    if keep:
        bits.append(f"  keep: {keep}")
    if source:
        bits.append(f"  source: {source}")
    if dest:
        bits.append(f"  dest: {dest}")
    return "\n".join(bits)


def format_apply_result(action_id: str, row: dict, message: str) -> str:
    """Compact one-action outcome for batch apply / ``/tidy last`` reports."""
    kind = str(row.get("kind") or "?")
    title = str(row.get("title") or "").strip()
    first = ""
    for line in str(message or "").splitlines():
        line = line.strip()
        if line:
            first = line
            break
    header = f"{action_id}  [{kind}]"
    if title:
        header = f"{header}  {title}"
    if not first:
        return header
    # Avoid repeating the same words when the apply message is already the title.
    if title and first.casefold() == title.casefold():
        return header
    return f"{header}\n  {first}"


def _duplicate_actions(
    copies: list[Copy],
    plex_db: Path | None,
    buckets: dict[str, tuple[Path, ...]],
    upgrade_paths: set[str],
) -> list[Action]:
    actions: list[Action] = []
    covered: set[str] = set()

    if plex_db and plex_db.exists():
        by_item = plex_parts_by_item(plex_db)
        height_by_path = {path_key(copy.path): copy.height for copy in copies}
        for item_id, parts in by_item.items():
            # Plex often keeps stale media_parts; only rank files that still exist.
            live = [
                (path, height)
                for path, height in parts
                if _regular_library_file(path)
            ]
            if len(live) < 2:
                continue
            ranked = []
            for path, height in live:
                ranked.append(
                    (
                        0 if _looks_like_extra(path) else 1,
                        height or height_by_path.get(path) or 0,
                        _file_size(path),
                        _bucket_rank(path, buckets),
                        path,
                    )
                )
            ranked.sort(
                key=lambda row: (row[0], row[1], row[2], -row[3]),
                reverse=True,
            )
            winner = ranked[0][4]
            winner_height = ranked[0][1]
            # Refuse auto-trash when no copy has a known height — size alone is a weak signal.
            if not any(height for _main, height, _size, _rank, _path in ranked):
                continue
            for _main, height, _size, _rank, loser in ranked[1:]:
                loser_key = path_key(loser)
                if loser_key in upgrade_paths or loser_key in covered:
                    continue
                # Require a known, strictly lower height — never trash on size alone.
                if not height or height >= (winner_height or 0):
                    continue
                if not _duplicate_pair_ok(winner, loser):
                    continue
                covered.add(path_key(loser))
                label = _label_for_path(copies, loser) or Path(loser).stem
                actions.append(
                    Action(
                        id=action_id("trash", loser, winner),
                        kind="trash",
                        priority=PRIORITY["trash"],
                        title=str(label),
                        detail=(
                            f"Duplicate on same Plex item #{item_id}. "
                            f"Keep {winner_height}p, trash {height}p copy."
                        ),
                        source=loser,
                        keep=winner,
                        status="pending",
                        confidence="plex",
                        keep_height=int(winner_height),
                        source_height=int(height),
                    )
                )

    # Weak groups for paths not already covered by Plex same-item dupes.
    groups: dict[tuple, list[Copy]] = {}
    for copy in copies:
        key = _weak_key(copy)
        if key is None:
            continue
        groups.setdefault(key, []).append(copy)
    for key, group in groups.items():
        unique: dict[str, Copy] = {}
        for copy in group:
            unique[path_key(copy.path)] = copy
        if len(unique) < 2:
            continue
        ranked = sorted(
            [
                copy for copy in unique.values()
                if _regular_library_file(copy.path)
            ],
            key=lambda copy: (
                0 if _looks_like_extra(copy.path) else 1,
                copy.height or 0,
                _file_size(copy.path),
                -_bucket_rank(copy.path, buckets),
            ),
            reverse=True,
        )
        if len(ranked) < 2:
            continue
        winner = ranked[0]
        if not any(copy.height for copy in ranked):
            continue
        for loser in ranked[1:]:
            loser_key = path_key(loser.path)
            if loser_key in covered or loser_key in upgrade_paths:
                continue
            if not loser.height or not winner.height or loser.height >= winner.height:
                continue
            if not _duplicate_pair_ok(winner.path, loser.path):
                continue
            covered.add(loser_key)
            # Title-only matches can collide; mark weak so /tidy apply dupes
            # skips them. Owner can review via /tidy list weak / apply weak.
            actions.append(
                Action(
                    id=action_id("trash", loser.path, winner.path),
                    kind="trash",
                    priority=PRIORITY["trash"],
                    title=winner.label,
                    detail=(
                        f"WEAK title match (not same Plex item). Keep {winner.height}p "
                        f"({Path(winner.path).name}), trash {loser.height}p. "
                        "Review with /tidy list weak; apply via /tidy apply weak …"
                    ),
                    source=loser.path,
                    keep=winner.path,
                    status="pending",
                    confidence="weak",
                    keep_height=int(winner.height),
                    source_height=int(loser.height),
                )
            )
    return actions


def _orphan_actions(
    copies: list[Copy],
    plex_known: set[str],
    sections: list[tuple[int, Path]],
    roots: list[Path] | tuple[Path, ...],
) -> list[Action]:
    actions = []
    # Group orphans by parent directory for fewer scan actions.
    by_dir: dict[str, list[Copy]] = {}
    blocked = []
    for copy in copies:
        key = path_key(copy.path)
        if key in plex_known:
            continue
        path = Path(copy.path)
        if not under_roots(path, roots):
            continue
        sid = section_id(sections, path.parent) if sections else None
        if sid is None:
            blocked.append(copy)
            continue
        parent = str(path.parent)
        by_dir.setdefault(parent, []).append(copy)
    for parent, group in sorted(by_dir.items()):
        sample = group[0]
        actions.append(
            Action(
                id=action_id("scan", parent),
                kind="scan",
                priority=PRIORITY["scan"],
                title=sample.label,
                detail=f"{len(group)} file(s) on disk but not in Plex under {parent}",
                source=parent,
                dest=parent,
                status="pending",
            )
        )
    for copy in blocked:
        actions.append(
            Action(
                id=action_id("blocked", copy.path),
                kind="report",
                priority=PRIORITY["report"],
                title=copy.label,
                detail=(
                    "On disk under library roots but not in any Plex section. "
                    "Add the folder in Plex, then /tidy again."
                ),
                source=copy.path,
                status="blocked",
            )
        )
    return actions


def _misplaced_actions(
    copies: list[Copy],
    buckets: dict[str, tuple[Path, ...]],
    genres_by_path: dict[str, set[str]],
    free_of,
    margin: int,
    skip_paths: set[str] | None = None,
    ratings_by_path: dict[str, str] | None = None,
) -> list[Action]:
    actions = []
    skip_paths = skip_paths or set()
    ratings_by_path = ratings_by_path or {}
    for copy in copies:
        if path_key(copy.path) in skip_paths:
            continue
        if _in_trash_tree(copy.path):
            continue
        current = bucket_of(copy.path, buckets)
        # Outside configured library roots (Downloads/Documents/…) — not tidy.
        if current is None:
            continue
        # Extras/featurettes stay with the parent show tree.
        if _looks_like_extra(copy.path):
            continue
        rating = ratings_by_path.get(path_key(copy.path))
        wanted = classify_copy(
            copy,
            genres_by_path.get(path_key(copy.path)),
            content_rating=rating,
        )
        if not wanted or wanted not in buckets:
            continue
        if current == wanted:
            continue
        # Trust intentional specialized shelves entirely (christmas/kids/anime/…).
        # Exceptions:
        # - Documentary → Standup for clear person specials.
        # - Kids → Movies/Shows when Plex rating is PG-13/R/TV-MA (Kindergarten
        #   Cop style posters must not stay on the kids shelf).
        if current in _SPECIALIZED_BUCKETS:
            title = " ".join(
                part for part in [(copy.show or ""), copy.title] if part
            )
            allow_doc_standup = (
                current == "documentary"
                and wanted == "standup"
                and _keep_on_standup_shelf(title)
            )
            allow_adult_off_kids = (
                current in {"kids_movies", "kids_shows"}
                and is_adult_rating(rating)
                and wanted not in {"kids_movies", "kids_shows"}
            )
            if not (allow_doc_standup or allow_adult_off_kids):
                continue
        # Show shelves keep extras, holiday episodes, and documentary/standup
        # clips with the series. Only allow show→show rehomes (kids/anime).
        if current in _SHOW_FAMILY and wanted not in _SHOW_FAMILY:
            # Adult-rated kids_shows leaving kids already cleared above; still
            # refuse generic show→movie extras.
            if not (
                current == "kids_shows"
                and is_adult_rating(rating)
                and wanted not in {"kids_movies", "kids_shows"}
            ):
                continue
        if copy.kind == "episode" and wanted not in _SHOW_FAMILY:
            continue
        action = _propose_move(copy, current, wanted, buckets, free_of, margin)
        if action is not None:
            actions.append(action)
    return actions


def _recovery_actions(
    copies: list[Copy],
    buckets: dict[str, tuple[Path, ...]],
    prior_moves: list[dict] | tuple[dict, ...],
    free_of,
    margin: int,
    ratings_by_path: dict[str, str] | None = None,
) -> list[Action]:
    """Undo earlier tidy moves that current policy would refuse.

    Yesterday's shows→movies / kids→shows / standup→movies applies left extras
    and specials in the wrong shelf; propose putting them back.
    """
    ratings_by_path = ratings_by_path or {}
    by_path = {path_key(copy.path): copy for copy in copies}
    # After layout renames, the ledger dest path may no longer exist — find the
    # same filename still sitting in the destination bucket.
    by_bucket_name: dict[tuple[str, str], list[Copy]] = {}
    for copy in copies:
        bucket = bucket_of(copy.path, buckets)
        if not bucket:
            continue
        key = (bucket, Path(copy.path).name.casefold())
        by_bucket_name.setdefault(key, []).append(copy)
    actions: list[Action] = []
    seen: set[str] = set()
    for row in prior_moves:
        if row.get("kind") != "move" or row.get("status") != "done":
            continue
        detail = str(row.get("detail") or "")
        matched = _MISPLACED_DETAIL.search(detail)
        if not matched:
            continue
        from_bucket = matched.group(1).strip().lower()
        to_bucket = matched.group(2).strip().lower()
        original_source = str(row.get("source") or "")
        current_path = str(row.get("dest") or "")
        if not current_path:
            continue
        copy = by_path.get(path_key(current_path))
        # Basename fallback when ledger dest was renamed after the move.
        # Require parent-folder overlap under generic shelves so common names
        # like Gag Reel.mkv cannot bind the wrong file.
        if copy is None and (
            to_bucket in _SPECIALIZED_BUCKETS
            or from_bucket in _SPECIALIZED_BUCKETS
        ):
            candidates = by_bucket_name.get(
                (to_bucket, Path(current_path).name.casefold())
            ) or []
            dest_folder = Path(current_path).parent.name.casefold()
            # Require parent-folder overlap either direction (folder may grow
            # or shrink after the move). Basename-only is not enough.
            ranked = []
            for item in candidates:
                parent = Path(item.path).parent.name.casefold()
                if dest_folder and parent and (
                    dest_folder in parent or parent in dest_folder
                ):
                    ranked.append(item)
            copy = ranked[0] if len(ranked) == 1 else None
        if copy is None:
            continue
        if path_key(copy.path) in seen:
            continue
        if _in_trash_tree(copy.path):
            continue
        title = " ".join(
            part for part in [(copy.show or ""), copy.title] if part
        )
        if not _should_undo_move(
            from_bucket,
            to_bucket,
            original_source,
            title,
            copy=copy,
            content_rating=ratings_by_path.get(path_key(copy.path)),
        ):
            continue
        if from_bucket not in buckets:
            continue
        current = bucket_of(copy.path, buckets)
        if current == from_bucket:
            continue
        # Prefer the exact original path when the parent folder still exists.
        orig = Path(original_source) if original_source else None
        if orig is not None and orig.parent.exists():
            dest = orig
            if path_key(dest) == path_key(copy.path):
                continue
            actions.append(
                Action(
                    id=action_id("undo-move", copy.path, from_bucket),
                    kind="move",
                    priority=PRIORITY["move"],
                    title=copy.label,
                    detail=f"Undo bad tidy move; return to {from_bucket}.",
                    source=copy.path,
                    dest=str(dest),
                    bucket=from_bucket,
                    status="pending",
                )
            )
            seen.add(path_key(copy.path))
            continue
        action = _propose_move(
            copy, current or to_bucket, from_bucket, buckets, free_of, margin,
            detail=f"Undo bad tidy move; return to {from_bucket}.",
            id_prefix="undo-move",
        )
        if action is not None:
            actions.append(action)
            seen.add(path_key(copy.path))
    return actions


def _should_undo_move(
    from_bucket: str,
    to_bucket: str,
    original_source: str,
    title: str,
    *,
    copy: Copy | None = None,
    content_rating: str | None = None,
) -> bool:
    if from_bucket == to_bucket:
        return False
    # Never should have left an intentional specialized shelf — except clear
    # person specials that Plex parked on Documentary (mirrors misplaced), and
    # adult-rated titles intentionally evicted from kids shelves.
    if from_bucket in _SPECIALIZED_BUCKETS:
        if (
            from_bucket == "documentary"
            and to_bucket == "standup"
            and _keep_on_standup_shelf(title)
        ):
            return False
        if (
            from_bucket in {"kids_movies", "kids_shows"}
            and to_bucket not in {"kids_movies", "kids_shows"}
            and is_adult_rating(content_rating)
        ):
            return False
        return True
    # Comedy "Title: Subtitle" false positives dumped features into Standup.
    if to_bucket == "standup" and from_bucket in {
        "movies", "shows", "kids_movies", "anime_movies",
    }:
        if copy is not None and (
            copy.kind == "episode" or copy.season is not None
        ):
            return True
        return not _keep_on_standup_shelf(title)
    # Show→movies (etc.) only when the original path/title looks like an extra
    # or episode — do not yank real features that lived under Shows.
    if from_bucket in _SHOW_FAMILY and to_bucket not in _SHOW_FAMILY:
        if copy is not None and (
            copy.kind == "episode" or copy.season is not None
        ):
            return True
        return bool(
            _looks_like_extra(original_source)
            or _EPISODEISH_TITLE.search(title or "")
            or _EPISODEISH_TITLE.search(original_source or "")
        )
    return False


# Comedians whose specials often omit the "Name: Special" colon form
# ("George Carlin Personal Favorites"). Matched against the stripped title core.
_STANDUP_COMEDIANS = frozenset({
    "alex borstein", "ali wong", "amy schumer", "andrew schulz", "anthony jeselnik",
    "bert kreischer", "bill burr", "bo burnham", "brad williams",
    "chris rock", "conan o'brien", "conan obrien", "dave chappelle",
    "david spade", "eddie izzard", "eddie murphy",
    "ellen degeneres", "gabriel iglesias", "george carlin", "hannah gadsby",
    "hasan minhaj", "iliza shlesinger", "jason leong", "jerry seinfeld",
    "jim gaffigan", "jimmy carr", "jo koy", "joe rogan", "john mulaney",
    "katt williams", "kevin hart", "leanne morgan", "louis c.k", "louis ck",
    "michelle wolf", "mitch hedberg", "moses storm", "nate bargatze",
    "norm macdonald", "patton oswalt", "richard pryor", "robin williams",
    "sarah silverman", "sebastian maniscalco", "steven wright",
    "taylor tomlinson", "tom segura", "trevor noah", "whitney cummings",
    "zach galifianakis",
})


# Without a "Name: Special" colon, comedian-prefix titles must still look like a
# special — not "Kevin Hart Ride Along" / "Eddie Murphy Beverly Hills Cop".
_STANDUP_SPECIALISH = re.compile(
    r"(?i)\b(?:"
    r"special|live|unplugged|favorites?|greatest|hits|collection|bits?|"
    r"standup|stand[\s-]?up|comedy|jammin|hour|raw\b|killed|"
    r"personal favorites"
    r")\b"
)

_HONORIFIC_PREFIX = re.compile(
    r"^(?:dr|ms|mr|mrs)\.?\s+",
    re.IGNORECASE,
)


def _comedian_in_title(core: str) -> bool:
    """True when ``core`` starts with a known comedian name.

    ``_title_core`` leaves colons glued to the surname (``morgan:``) and turns
    ``C.K.`` into ``c k``, so normalize before comparing.
    """
    norm = re.sub(r"\s+", " ", (core or "").replace(":", " ")).strip()
    if not norm:
        return False
    norm = _HONORIFIC_PREFIX.sub("", norm)
    for name in _STANDUP_COMEDIANS:
        # "louis c.k" → "louis c k" to match dot→space in ``_title_core``.
        name_spaced = re.sub(r"\s+", " ", name.replace(".", " ")).strip()
        if norm == name_spaced or norm.startswith(name_spaced + " "):
            return True
        name_compact = name.replace(".", "").strip()
        if name_compact != name_spaced and (
            norm == name_compact or norm.startswith(name_compact + " ")
        ):
            return True
    return False


def _looks_like_standup_special(title: str) -> bool:
    """True for known-comedian specials by title (no Plex genres required).

    Unknown comedians still route via Plex ``stand-up`` genre in ``classify_copy``.
    Colon form alone is not enough — that caught Pink Floyd / Sesame Street.
    """
    text = (title or "").strip()
    if not text or "concert" in text.casefold():
        return False
    if _NOT_STANDUP_TITLE.search(text):
        return False
    core = _title_core(text)
    if not core or not _comedian_in_title(core):
        return False
    # Known comedian: "Name: Special" or colon-free with special-shaped words.
    if ":" in text or _STANDUP_SPECIAL.search(text):
        return True
    return bool(_STANDUP_SPECIALISH.search(text))


def _keep_on_standup_shelf(title: str) -> bool:
    """True when recovery / doc→standup should treat ``title`` as intentional standup.

    Slightly broader than ``_looks_like_standup_special``: after a move Plex may
    drop the colon, so a known comedian + denylist is enough to keep the file.
    """
    if _looks_like_standup_special(title):
        return True
    text = (title or "").strip()
    if not text or "concert" in text.casefold():
        return False
    if _NOT_STANDUP_TITLE.search(text):
        return False
    core = _title_core(text)
    return bool(core and _comedian_in_title(core))


def _propose_move(
    copy: Copy,
    current: str | None,
    wanted: str,
    buckets: dict[str, tuple[Path, ...]],
    free_of,
    margin: int,
    *,
    detail: str | None = None,
    id_prefix: str = "move",
) -> Action | None:
    roots = buckets.get(wanted) or ()
    if not roots:
        return None
    size = _file_size(copy.path)
    dest_root = _pick_root(roots, size, margin, free_of)
    if dest_root is None:
        return Action(
            id=action_id(f"{id_prefix}-blocked", copy.path, wanted),
            kind="report",
            priority=PRIORITY["report"],
            title=copy.label,
            detail=f"Belongs in {wanted}, but no drive has enough free space.",
            source=copy.path,
            bucket=wanted,
            status="blocked",
        )
    dest = expected_path(copy, dest_root)
    if dest is None:
        return None
    if path_key(dest) == path_key(copy.path):
        return None
    return Action(
        id=action_id(id_prefix, copy.path, dest),
        kind="move",
        priority=PRIORITY["move"],
        title=copy.label,
        detail=detail or f"Misplaced in {current or 'unknown'}; move to {wanted}.",
        source=copy.path,
        dest=str(dest),
        bucket=wanted,
        status="pending",
    )


def _layout_actions(
    copies: list[Copy],
    buckets: dict[str, tuple[Path, ...]],
) -> list[Action]:
    """Propose conservative in-place renames only.

    Full Plex-style rewrites (strip episode titles, drop show years, pad seasons)
    are too lossy for an existing library. Only clean clear release-group folder
    clutter on movies, and keep the original filename.
    """
    actions = []
    for copy in copies:
        if _looks_like_extra(copy.path) or _in_trash_tree(copy.path):
            continue
        # Episodes keep their titles/years/season wording — do not rewrite.
        if copy.kind == "episode" or copy.season is not None:
            continue
        current_bucket = bucket_of(copy.path, buckets)
        if not current_bucket:
            continue
        roots = buckets.get(current_bucket) or ()
        root = _root_for(Path(copy.path), roots)
        if root is None:
            continue
        expected = _gentle_movie_layout_dest(copy, root)
        if expected is None:
            continue
        if path_key(expected) == path_key(copy.path):
            continue
        # Only rewrite layout when the destination is free or is the same file.
        if expected.exists() and path_key(expected) != path_key(copy.path):
            actions.append(
                Action(
                    id=action_id("rename-blocked", copy.path, expected),
                    kind="report",
                    priority=PRIORITY["report"],
                    title=copy.label,
                    detail=(
                        f"Release clutter under {root.name}, but clean folder "
                        f"already exists: {expected.parent.name}"
                    ),
                    source=copy.path,
                    dest=str(expected),
                    bucket=current_bucket,
                    status="blocked",
                )
            )
            continue
        actions.append(
            Action(
                id=action_id("rename", copy.path, expected),
                kind="rename",
                priority=PRIORITY["rename"],
                title=copy.label,
                detail=(
                    f"Release clutter under {root.name}; "
                    f"clean folder name (keep filename)."
                ),
                source=copy.path,
                dest=str(expected),
                bucket=current_bucket,
                status="pending",
            )
        )
    return actions


_YEAR_SUFFIX = re.compile(r"\s*\((?:19|20)\d{2}\)\s*$")


def _title_repair_actions(
    copies: list[Copy],
    buckets: dict[str, tuple[Path, ...]],
    prior_moves,
) -> list[Action]:
    """Rename movie folders an earlier tidy move named with a clipped title.

    Only folders tidy itself created, holding just this one video, whose name
    is a word-subset of the Plex title ("Hocus Pocus" for "Hocus Pocus 2").
    """
    made_by_tidy = {
        path_key(Path(str(row.get("dest"))).parent)
        for row in prior_moves
        if row.get("status") == "done"
        and row.get("kind") in {"move", "rename"}
        and row.get("dest")
    }
    if not made_by_tidy:
        return []
    actions: list[Action] = []
    for copy in copies:
        if copy.kind != "movie" or not copy.title or not copy.year:
            continue
        path = Path(copy.path)
        parent = path.parent
        if path_key(parent) not in made_by_tidy:
            continue
        if _looks_like_extra(copy.path) or _in_trash_tree(copy.path):
            continue
        bucket = bucket_of(copy.path, buckets)
        roots = buckets.get(bucket or "") or ()
        root = _root_for(path, roots)
        if root is None or path_key(parent) == path_key(root):
            continue
        proper = _movie_folder_name(copy, path)
        if path_key(parent.name) == path_key(proper):
            continue
        if not _clipped_title(parent.name, proper):
            continue
        if f"({copy.year})" not in parent.name:
            continue
        inv = inventory(parent)
        if inv.truncated or len(inv.videos) != 1:
            continue
        dest = parent.parent / proper / path.name
        if os.path.lexists(dest.parent):
            continue
        actions.append(
            Action(
                id=action_id("title-fix", copy.path, dest),
                kind="rename",
                priority=PRIORITY["rename"],
                title=copy.label,
                detail=(
                    f"Earlier tidy move clipped the title; rename folder "
                    f"{parent.name} → {proper}."
                ),
                source=copy.path,
                dest=str(dest),
                bucket=bucket,
                status="pending",
            )
        )
    return actions


_WORDS = re.compile(r"[a-z0-9]+")
_EDITION_WORDS = frozenset({
    "remastered", "extended", "unrated", "uncut", "directors", "cut",
    "edition", "imax", "repack", "proper", "theatrical",
})
_ARTICLE_WORDS = frozenset({"the", "a", "an"})


def _clipped_title(current: str, proper: str) -> bool:
    """True when ``current`` is ``proper`` with real title words missing.

    Punctuation-only differences ("Ace Ventura - Pet Detective") and
    Plex titles carrying release tags never count.
    """
    have = _WORDS.findall(_YEAR_SUFFIX.sub("", current).casefold())
    want = _WORDS.findall(_YEAR_SUFFIX.sub("", proper).casefold())
    if not have or not want:
        return False
    if any(word in TAGS or word in _EDITION_WORDS for word in want):
        return False
    missing = set(want) - set(have)
    if not missing or not set(have) <= set(want):
        return False
    return not missing <= _ARTICLE_WORDS


def _leftover_actions(
    copies: list[Copy],
    prior_moves,
    roots,
) -> list[Action]:
    """Old folders that tidy moves left holding subtitles and release junk."""
    done = [
        row for row in prior_moves
        if row.get("status") == "done"
        and row.get("kind") in {"move", "rename", "trash"}
        and row.get("source")
    ]
    if not done:
        return []
    next_hop = {
        path_key(str(row["source"])): str(row["dest"])
        for row in done
        if row.get("kind") in {"move", "rename"} and row.get("dest")
    }
    by_name: dict[str, list[str]] = {}
    for copy in copies:
        by_name.setdefault(Path(copy.path).name.casefold(), []).append(copy.path)
        if copy.kind == "movie":
            by_name.setdefault(_LABEL_KEY + copy.label.casefold(), []).append(copy.path)
    groups: dict[str, list[dict]] = {}
    for row in done:
        groups.setdefault(path_key(Path(str(row["source"])).parent), []).append(row)
    actions: list[Action] = []
    for rows in groups.values():
        folder = Path(str(rows[0]["source"])).parent
        if any(
            row.get("dest") and path_key(Path(str(row["dest"])).parent) == path_key(folder)
            for row in rows
        ):
            continue
        if not os.path.lexists(folder) or is_link_or_junction(folder):
            continue
        if holds_root(folder, roots) or not under_roots(folder, roots) or _in_trash_tree(folder):
            continue
        inv = inventory(folder, stop_at_video=True)
        if inv.truncated or inv.videos:
            continue
        inv = inventory(folder)
        pairs: list[tuple[str, str]] = []
        for row in rows:
            if row.get("kind") == "trash":
                continue
            current = _current_location(row, next_hop, by_name)
            if current is not None:
                pairs.append((str(row["source"]), current))
        solo = len(rows) == 1 and bool(pairs)
        siblings = [Path(str(row["source"])).stem for row in rows]
        remaining = list(inv.subtitles)
        carry = 0
        for old_video, current in pairs:
            moves, _dupes, remaining = plan_carry(
                Path(old_video), Path(current), remaining,
                solo=solo, other_stems=siblings, check_bytes=False,
            )
            carry += len(moves)
        label = folder.name
        too_big = inv.junk_bytes > sidecars.MAX_JUNK_TOTAL_BYTES
        if inv.unknown or remaining or too_big:
            why = []
            if too_big:
                why.append(f"{inv.junk_bytes // 1_000_000} MB of extras is too much to treat as junk")
            if inv.unknown:
                kinds = sorted({path.suffix.lower() or path.name for path in inv.unknown})
                why.append(f"{len(inv.unknown)} unrecognised file(s) ({', '.join(kinds[:5])})")
            if remaining:
                why.append(f"{len(remaining)} subtitle(s) with no video to follow")
            actions.append(
                Action(
                    id=action_id("leftover-blocked", folder),
                    kind="report",
                    priority=PRIORITY["report"],
                    title=label,
                    detail="Old folder from a tidy move kept: " + "; ".join(why) + ".",
                    source=str(folder),
                    status="blocked",
                )
            )
            continue
        junk_kinds = sorted({path.suffix.lower() or path.name for path in inv.junk})
        bits = []
        if carry:
            dest_dirs = sorted({str(Path(current).parent) for _old, current in pairs})
            bits.append(f"move {carry} subtitle(s) to {dest_dirs[0]}" + (
                f" (+{len(dest_dirs) - 1} more)" if len(dest_dirs) > 1 else ""
            ))
        if inv.junk:
            bits.append(f"recycle {len(inv.junk)} junk file(s) ({', '.join(junk_kinds[:6])})")
        if not bits:
            bits.append("remove the empty folder")
        actions.append(
            Action(
                id=action_id("leftover", folder),
                kind="leftover",
                priority=PRIORITY["leftover"],
                title=label,
                detail="Old folder left by a tidy move: " + "; ".join(bits) + ".",
                source=str(folder),
                dest=str(Path(pairs[0][1]).parent) if pairs else None,
                status="pending",
                pairs=tuple(pairs),
                solo=solo,
            )
        )
    return actions


_LABEL_KEY = "\0label:"


def _current_location(row: dict, next_hop: dict[str, str], by_name: dict[str, list[str]]) -> str | None:
    """Where a moved video lives now: follow later tidy moves, then a unique filename."""
    dest = str(row.get("dest") or "")
    seen: set[str] = set()
    while dest and not os.path.lexists(dest) and path_key(dest) in next_hop:
        if path_key(dest) in seen:
            break
        seen.add(path_key(dest))
        dest = next_hop[path_key(dest)]
    if dest and os.path.isfile(dest):
        return dest
    keys = [
        Path(str(row.get("dest") or "")).name.casefold(),
        Path(str(row["source"])).name.casefold(),
    ]
    if row.get("title"):
        keys.append(_LABEL_KEY + str(row["title"]).casefold())
    for key in keys:
        matches = by_name.get(key) or []
        if len(matches) == 1 and os.path.isfile(matches[0]):
            return matches[0]
    return None


def _gentle_movie_layout_dest(copy: Copy, root: Path) -> Path | None:
    """Return a cleaned movie path only when the parent folder has release junk.

    Keeps the original filename. Prefers stripping junk from the existing
    ``Title (Year) [YTS…]`` folder so numbers like ``This Is 40`` / ``Rush Hour 3``
    survive. Falls back to Plex title only for dotted release folders.
    """
    path = Path(copy.path)
    parent = path.parent
    name = path.name.casefold()
    if name.startswith("extra ") or name.startswith("extras ") or name.startswith("extra."):
        return None
    try:
        under_root = parent == root or root in parent.parents
    except (OSError, ValueError):
        log.debug("tidy._gentle_movie_layout_dest: handled (OSError, ValueError)", exc_info=True)
        under_root = False
    if not under_root:
        return None
    # Multi-movie packs — leave alone (would peel one title out of the set).
    if _COLLECTION_PACK.search(parent.name):
        return None
    directly_under_root = parent == root
    junk_folder = _RELEASE_FOLDER_JUNK.search(parent.name) is not None
    # Loose files on the bucket root: only act when the filename itself has
    # release clutter (do not wrap an already-clean Title (Year).mkv).
    junk_name = (
        _RELEASE_FOLDER_JUNK.search(path.name) is not None
        or _title_looks_like_release(path.stem)
    )
    if directly_under_root:
        if not junk_name:
            return None
    elif not junk_folder:
        return None

    stripped = None if directly_under_root else _strip_release_junk_folder(parent.name)
    if stripped:
        clean_folder = safe_name(stripped)
    else:
        # Dotted release folder or file on the root. Prefer a clean Plex title
        # (keeps "This Is 40"); humanize when Plex itself stored a release dump.
        label = Label(
            "movie",
            _layout_movie_title(copy, path, directly_under_root=directly_under_root),
            copy.year,
        )
        clean_folder = movie_folder(label)

    base = root if directly_under_root else parent.parent
    try:
        if base != root and root not in base.parents:
            return None
    except (OSError, ValueError):
        log.debug("tidy._gentle_movie_layout_dest: handled (OSError, ValueError)", exc_info=True)
        return None
    # Avoid Title (Year)/Title (Year)/file when junk sat under an already-clean folder.
    if path_key(base.name) == path_key(clean_folder):
        return base / path.name
    dest = base / clean_folder / path.name
    if path_key(dest) == path_key(path):
        return None
    return dest


def _strip_release_junk_folder(name: str) -> str | None:
    """Return ``Title (Year)`` when ``name`` is that plus release brackets/tags."""
    text = (name or "").strip()
    if not text or not _RELEASE_FOLDER_JUNK.search(text):
        return None
    matched = _TITLE_YEAR_HEAD.match(text)
    if not matched:
        return None
    head = matched.group("head").strip()
    junk = matched.group("junk") or ""
    if not head or not junk.strip():
        return None
    if path_key(head) == path_key(text):
        return None
    return head


def _layout_movie_title(
    copy: Copy,
    path: Path,
    *,
    directly_under_root: bool = False,
) -> str:
    """Folder title for dotted release layouts; keep sequel digits."""
    raw = (copy.title or "").strip()
    if raw and not _title_looks_like_release(raw):
        return raw
    # Never seed from the bucket root name (e.g. "Movies") when the file sits
    # directly under it — use the filename stem instead.
    if directly_under_root:
        seed = raw or path.stem
    else:
        seed = raw or path.parent.name or path.stem
    return _humanize_release_title(seed) or raw or path.stem


def _title_looks_like_release(text: str) -> bool:
    if _RELEASE_FOLDER_JUNK.search(text):
        return True
    # Some.Like.It.Hot.1959.REMASTERED.1080p…
    if text.count(".") >= 2 and YEAR.search(text):
        return True
    return False


def _humanize_release_title(text: str) -> str:
    """Strip release tokens; keep short digit words (3, 40) unlike cleaned_title."""
    work = (text or "").strip()
    suffix = Path(work).suffix.lower()
    if suffix in VIDEO_EXTENSIONS:
        work = work[: -len(suffix)]
    work = YEAR.sub(" ", work)
    work = re.sub(r"\[[^\]]*\]", " ", work)
    work = re.sub(r"\{[^}]*\}", " ", work)
    work = re.sub(r"[._]+", " ", work)
    kept: list[str] = []
    for word in work.split():
        token = word.strip(" -()[]")
        if not token:
            continue
        lower = token.lower()
        if lower in TAGS or lower in _LAYOUT_EXTRA_TAGS:
            continue
        if lower in RESOLUTION_NUMBERS or f".{lower}" in VIDEO_EXTENSIONS:
            continue
        parts = [part for part in re.split(r"[-]+", lower) if part]
        if parts and all(
            part in TAGS or part in _LAYOUT_EXTRA_TAGS or part in RESOLUTION_NUMBERS
            for part in parts
        ):
            continue
        # Drop pure digit tokens only when they are resolution heights.
        if token.isdigit() and token in RESOLUTION_NUMBERS:
            continue
        kept.append(token)
    title = re.sub(r"\s+", " ", " ".join(kept)).strip(" -")
    return title


def _space_notes(buckets: dict[str, tuple[Path, ...]], free_of) -> list[str]:
    def _free(path: Path) -> int:
        if free_of is not None:
            return int(free_of(path))
        return int(shutil.disk_usage(path).free)

    lines = ["Drive space:"]
    seen = set()
    for name in BUCKET_ORDER:
        for root in buckets.get(name) or ():
            key = path_key(root)
            if key in seen:
                continue
            seen.add(key)
            try:
                if not Path(root).exists():
                    lines.append(f"  {root}: not connected")
                    continue
                free = _free(Path(root))
            except OSError:
                log.debug("tidy._space_notes: handled OSError", exc_info=True)
                lines.append(f"  {root}: not connected")
                continue
            lines.append(f"  {root}: {gb(free)} free  [{name}]")
    return lines if len(lines) > 1 else []


def _apply_trash(
    row, roots, trash_dir, plex, library, recycle=None, upgrade_paths=None,
) -> str:
    source = Path(str(row.get("source") or ""))
    keep = str(row.get("keep") or "")
    if not keep:
        raise OSError("Duplicate trash requires a keep path.")
    keep_path = Path(keep)
    # Re-validate ledger paths at apply time (do not trust a tampered tidy.json).
    _assert_safe_library_file(keep_path, roots, label="Keep path")
    _assert_safe_library_file(source, roots, label="Source path")
    if path_key(source) == path_key(keep_path):
        raise OSError("Duplicate trash source and keep path must differ.")
    claimed = {path_key(path) for path in (upgrade_paths or set())}
    if path_key(source) in claimed or path_key(keep_path) in claimed:
        raise OSError(
            "That file is claimed by an active upgrade; finish /drop or /keep, then re-run /tidy."
        )
    if not _duplicate_pair_ok(str(keep_path), str(source)):
        raise OSError(
            "Keep/source no longer look like the same title; re-run /tidy."
        )
    # Prefer Plex/audit heights; filename tags are easy to spoof or misname.
    keep_height = _row_height(row.get("keep_height")) or video_height(keep_path.name)
    source_height = _row_height(row.get("source_height")) or video_height(source.name)
    if not keep_height or not source_height:
        raise OSError(
            "Could not re-verify resolution for this duplicate; re-run /tidy."
        )
    if source_height >= keep_height:
        raise OSError(
            "Source is no longer lower resolution than keep; re-run /tidy."
        )
    dest = move_to_trash(
        source,
        trash_dir,
        roots,
        title=str(row.get("title") or ""),
        recycle=recycle,
    )
    parents = []
    if source.parent.exists():
        parents.append(source.parent)
    if plex is not None and parents:
        notes, _refreshed = plex.refresh_dirs(parents)
    else:
        notes = []
    if library is not None:
        library.invalidate()
    where = "Recycle Bin" if dest == RECYCLE_BIN else str(dest)
    message = f"Trashed duplicate:\n{source}\n→ {where}"
    if notes:
        message += "\n" + "\n".join(notes)
    return message


def _apply_scan(row, plex, roots) -> str:
    directory = Path(str(row.get("source") or row.get("dest") or ""))
    try:
        info = directory.lstat()
    except OSError as exc:
        raise OSError("Scan path is missing.") from exc
    if stat.S_ISLNK(info.st_mode):
        raise OSError("Refusing to scan a symlink path from the tidy ledger.")
    try:
        resolved = directory.resolve()
    except OSError as exc:
        raise OSError("Scan path is missing.") from exc
    if not under_roots(resolved, roots):
        raise OSError("Refusing to scan a folder outside the library roots.")
    if plex is None:
        return f"Files are in {resolved}. Plex scan is not configured."
    notes, refreshed = plex.refresh_dirs([resolved])
    if refreshed:
        return "\n".join(notes) or f"Asked Plex to scan {resolved}."
    detail = "\n".join(notes) if notes else f"Could not scan {resolved}."
    raise OSError(detail)


def _apply_move(
    row, roots, plex, library, free_of, margin,
    *,
    trash_dir: Path | None = None,
    recycle: bool | None = None,
) -> str:
    source = Path(str(row.get("source") or ""))
    dest = Path(str(row.get("dest") or ""))
    _assert_safe_library_file(source, roots)
    # Destination must stay under some configured library root.
    if not under_roots(dest, roots):
        raise OSError("Refusing to move outside the library roots.")
    if not confined(dest, _owning_root(dest, roots)):
        raise OSError("Refusing to move outside the destination root.")
    if dest.exists() and path_key(dest) != path_key(source):
        raise OSError("Destination already exists.")
    needed = _file_size(source)
    owning = _owning_root(dest, roots)
    if free_of is None:
        def free_of(path: Path) -> int:
            return int(shutil.disk_usage(path).free)
    # Same-volume renames need no extra free space beyond the file itself.
    try:
        same_drive = source.resolve().anchor == dest.resolve().anchor
    except OSError:
        log.debug("tidy._apply_move: handled OSError", exc_info=True)
        same_drive = False
    if not same_drive:
        free = int(free_of(owning))
        if free < needed + margin:
            raise OSError("Not enough free space on the destination drive.")
    old_dir = source.parent
    subtitles, solo, siblings = _subtitles_before_move(source, roots)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _assert_safe_library_file(source, roots)
    if not under_roots(dest, roots):
        raise OSError("Refusing to move outside the library roots.")
    # Cross-disk moves copy then delete; Ctrl+C mid-copy can leave a partial dest.
    try:
        shutil.move(str(source), str(dest))
    except BaseException:
        _cleanup_partial_dest(source, dest)
        raise
    if not under_roots(dest, roots):
        raise OSError("Move escaped the library roots.")
    # The video is already in place; sidecar trouble only adds notes.
    side_notes = _carry_and_settle(
        source, dest, subtitles, roots, trash_dir,
        solo=solo, recycle=recycle, siblings=siblings,
    )
    if path_key(old_dir) != path_key(dest.parent):
        _prune_empty_parents(old_dir, roots)
    if library is not None:
        # Update the in-memory index before Plex scan so a SQLite blip cannot
        # leave the move unmarked after the file is already relocated.
        library.remember_move(source, dest)
    parents = [source.parent, dest.parent]
    notes = []
    if plex is not None:
        try:
            notes, _refreshed = plex.refresh_dirs(parents)
        except OSError as exc:
            # Keep the move; Plex can catch up on the next scan.
            log.warning("tidy._apply_move: handled OSError", exc_info=True)
            notes = [f"Moved, but Plex scan failed: {exc}"]
    message = f"Moved:\n{source}\n→ {dest}"
    if side_notes:
        message += "\n" + "\n".join(side_notes)
    if notes:
        message += "\n" + "\n".join(notes)
    return message


def _subtitles_before_move(source: Path, roots) -> tuple[list[Path], bool, list[str]]:
    """Subtitles near ``source``, whether it is the folder's only video, sibling stems."""
    folder = source.parent
    if holds_root(folder, roots) or is_link_or_junction(folder):
        return stem_subtitles(folder, source.stem), False, sibling_video_stems(folder, source)
    inv = inventory(folder)
    if inv.truncated:
        return stem_subtitles(folder, source.stem), False, sibling_video_stems(folder, source)
    others = [video.stem for video in inv.videos if path_key(video) != path_key(source)]
    solo = not others and any(path_key(video) == path_key(source) for video in inv.videos)
    return inv.subtitles, solo, others


def _carry_and_settle(
    source: Path,
    dest: Path,
    subtitles: list[Path],
    roots,
    trash_dir: Path | None,
    *,
    solo: bool,
    recycle: bool | None,
    siblings=(),
) -> list[str]:
    notes: list[str] = []
    try:
        carried = carry_subtitles(
            source, dest, subtitles, roots, solo=solo, other_stems=siblings,
        )
    except OSError as exc:
        log.warning("tidy._carry_and_settle: subtitle carry failed", exc_info=True)
        return [f"Subtitles not moved: {exc}"]
    if carried.moved:
        notes.append(f"Moved {len(carried.moved)} subtitle file(s) with it.")
    if carried.failed:
        notes.append("Subtitle problems: " + "; ".join(carried.failed[:5]))
    if path_key(source.parent) == path_key(dest.parent):
        return notes
    notes.extend(
        settle_folder(
            source.parent, roots, trash_dir,
            recycle=recycle,
            accounted={path_key(path) for path in carried.duplicates},
        )
    )
    return notes


def _apply_leftover(row, roots, plex, trash_dir: Path | None, *, recycle: bool | None) -> str:
    """Carry stranded subtitles to their video, then recycle a junk-only old folder."""
    folder = Path(str(row.get("source") or ""))
    if not str(row.get("source") or "") or not os.path.lexists(folder):
        return f"Old folder is already gone: {folder}"
    if holds_root(folder, roots) or not under_roots(folder, roots) or _in_trash_tree(folder):
        raise OSError("Refusing to clean a library root or a folder outside the roots.")
    if is_link_or_junction(folder):
        raise OSError("Refusing to clean a linked folder.")
    inv = inventory(folder)
    if inv.truncated:
        raise OSError("Old folder has too many files to check safely.")
    if inv.videos:
        raise OSError("Old folder has video in it again; left alone.")
    remaining = list(inv.subtitles)
    moved: list[tuple[Path, Path]] = []
    duplicates: set[str] = set()
    problems: list[str] = []
    solo = bool(row.get("solo"))
    siblings = [
        Path(str(pair[0])).stem
        for pair in row.get("pairs") or []
        if isinstance(pair, (list, tuple)) and pair
    ]
    for pair in row.get("pairs") or []:
        try:
            old_video, current = Path(str(pair[0])), Path(str(pair[1]))
        except (IndexError, TypeError):
            log.debug("tidy._apply_leftover: handled malformed pair", exc_info=True)
            continue
        if path_key(old_video.parent) != path_key(folder):
            problems.append(f"skipped pair outside this folder: {old_video.name}")
            continue
        try:
            _assert_safe_library_file(current, roots, label="Moved video")
        except OSError as exc:
            log.debug("tidy._apply_leftover: handled OSError", exc_info=True)
            problems.append(f"{current.name}: {exc}")
            continue
        if current.suffix.lower() not in MEDIA_EXTENSIONS:
            problems.append(f"{current.name}: not a video")
            continue
        result = carry_subtitles(
            old_video, current, remaining, roots,
            solo=solo, other_stems=siblings,
        )
        moved.extend(result.moved)
        duplicates.update(path_key(path) for path in result.duplicates)
        problems.extend(result.failed)
        remaining = result.left
    settle = settle_folder(folder, roots, trash_dir, recycle=recycle, accounted=duplicates)
    lines = [f"Old folder: {folder}"]
    if moved:
        dest_dirs = sorted({str(dest.parent) for _source, dest in moved})
        lines.append(f"Moved {len(moved)} subtitle file(s) to {', '.join(dest_dirs)}")
    if duplicates:
        lines.append(f"{len(duplicates)} subtitle(s) were identical copies; recycled with the folder.")
    lines.extend(settle)
    if problems:
        lines.append("Problems: " + "; ".join(problems[:5]))
    if moved and plex is not None:
        try:
            scan_notes, _refreshed = plex.refresh_dirs(
                sorted({dest.parent for _source, dest in moved}, key=str)
            )
            lines.extend(scan_notes)
        except OSError as exc:
            log.warning("tidy._apply_leftover: Plex scan failed", exc_info=True)
            lines.append(f"Plex scan failed: {exc}")
    if os.path.lexists(folder):
        # Not sticky-done: a later audit re-proposes it once the blocker is gone.
        raise OSError(" ".join(lines[1:]) or "Old folder could not be cleaned.")
    return "\n".join(lines)


def _cleanup_partial_dest(source: Path, dest: Path) -> None:
    """Remove an incomplete cross-disk copy when source is still present."""
    try:
        if not source.exists() or not dest.exists():
            return
        if path_key(source) == path_key(dest):
            return
        dest.unlink(missing_ok=True)
    except OSError:
        log.warning("tidy._cleanup_partial_dest: handled OSError", exc_info=True)
        pass


def _assert_safe_library_file(source: Path, roots, *, label: str = "Library file") -> None:
    try:
        info = source.lstat()
    except OSError as exc:
        raise OSError(f"{label} is missing.") from exc
    if stat.S_ISLNK(info.st_mode):
        raise OSError("Refusing to move a symlink.")
    if not stat.S_ISREG(info.st_mode):
        raise OSError("Refusing to move a non-regular library path.")
    if not under_roots(source, roots):
        raise OSError("Refusing to move a file outside the library roots.")


def _row_height(value) -> int | None:
    try:
        height = int(value)
    except (TypeError, ValueError):
        log.debug("tidy._row_height: handled (TypeError, ValueError)", exc_info=True)
        return None
    return height if height > 0 else None


def _regular_library_file(path: str | Path) -> bool:
    try:
        info = Path(path).lstat()
    except OSError:
        log.debug("tidy._regular_library_file: handled OSError", exc_info=True)
        return False
    return stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode)


def _looks_like_extra(path: str | Path) -> bool:
    """True for extras/bonus folders or after-show style filenames."""
    text = str(path).replace("/", "\\")
    parts = [part for part in text.split("\\") if part]
    for part in parts[:-1]:
        lowered = part.strip().casefold()
        if lowered in _EXTRA_DIR_NAMES or lowered.startswith("season ") and "extra" in lowered:
            return True
        if "after-show" in lowered or "bonus" in lowered:
            return True
    stem = Path(parts[-1] if parts else "").stem
    if is_sample_or_trailer(stem):
        return True
    name = stem.casefold()
    return any(marker in name for marker in _EXTRA_NAME_MARKERS)


def _in_trash_tree(path: str | Path) -> bool:
    """True when a path segment is a trash/recycle folder (never rehome those)."""
    for part in Path(path).parts:
        lowered = part.strip().casefold()
        if lowered in {"_trash", "trash", "$recycle.bin", "recycle.bin"}:
            return True
    return False


def _duplicate_pair_ok(keep: str | Path, loser: str | Path) -> bool:
    """Reject Plex same-item pairs that are clearly different titles/extras.

    Title similarity uses **filenames only** — full paths pollute tokens with the
    show folder name and make unrelated episodes look related.
    """
    keep_s = str(keep)
    loser_s = str(loser)
    keep_extra = _looks_like_extra(keep_s)
    loser_extra = _looks_like_extra(loser_s)
    # Never trash a main library file just to keep an extras/bonus clip.
    if keep_extra and not loser_extra:
        return False
    # Stem only — extensions like ".avi" must not count as title overlap.
    keep_name = parse_request(Path(keep_s).stem)
    loser_name = parse_request(Path(loser_s).stem)
    keep_season, keep_episode = _season_episode(keep_s, keep_name)
    loser_season, loser_episode = _season_episode(loser_s, loser_name)
    if (
        keep_season is not None
        and keep_episode is not None
        and loser_season is not None
        and loser_episode is not None
        and (keep_season, keep_episode) != (loser_season, loser_episode)
    ):
        return False
    keep_tokens = set(keep_name.tokens)
    loser_tokens = set(loser_name.tokens)
    # Both opaque: allow. One-sided opaque vs titled: treat as no overlap.
    if not keep_tokens and not loser_tokens:
        return True
    overlap = keep_tokens & loser_tokens
    if not overlap:
        return False
    # If each filename has its own exclusive title words, they are different
    # episodes even when they share show tokens (Doctor Who "cosmic time" vs
    # "firemaker", both tagged S01E04 on the same Plex item).
    keep_only = keep_tokens - loser_tokens
    loser_only = loser_tokens - keep_tokens
    if keep_only and loser_only:
        return False
    union = keep_tokens | loser_tokens
    # Sparse vs verbose names that only share a show word (low Jaccard).
    if len(union) >= 4 and (len(overlap) / len(union)) <= 0.4:
        return False
    return True


def _season_episode(path: str, parsed: Request) -> tuple[int | None, int | None]:
    if parsed.season is not None and parsed.episode is not None:
        return parsed.season, parsed.episode
    fuller = parse_request(path.replace("\\", " ").replace("/", " "))
    if fuller.season is not None and fuller.episode is not None:
        return fuller.season, fuller.episode
    return parsed.season, parsed.episode


def _prune_empty_parents(start: Path, roots) -> None:
    current = start
    while True:
        if not under_roots(current, roots):
            return
        if any(confined(current, Path(root)) and path_key(current) == path_key(root) for root in roots):
            return
        try:
            next(current.iterdir())
            return
        except StopIteration:
            log.debug("tidy._prune_empty_parents: handled StopIteration", exc_info=True)
            pass
        except OSError:
            log.debug("tidy._prune_empty_parents: handled OSError", exc_info=True)
            return
        parent = current.parent
        try:
            current.rmdir()
        except OSError:
            log.debug("tidy._prune_empty_parents: handled OSError", exc_info=True)
            return
        current = parent


def _owning_root(path: Path, roots) -> Path:
    best = None
    best_len = -1
    for root in roots:
        root = Path(root)
        if confined(path, root):
            length = len(str(root))
            if length > best_len:
                best = root
                best_len = length
    if best is None:
        raise OSError("Path is not under any library root.")
    return best


def _root_for(path: Path, roots: tuple[Path, ...]) -> Path | None:
    best = None
    best_len = -1
    for root in roots:
        if confined(path, root):
            length = len(str(root))
            if length > best_len:
                best = root
                best_len = length
    return best


def _pick_root(roots, needed: int, margin: int, free_of) -> Path | None:
    if free_of is None:
        def free_of(path: Path) -> int:
            return int(shutil.disk_usage(path).free)
    report = survey(roots, needed, margin, free_of)
    return report.root


def _plex_known_paths(plex_db: Path | None) -> set[str]:
    if plex_db is None or not plex_db.exists():
        return set()
    known = set()
    for parts in plex_parts_by_item(plex_db).values():
        for path, _height in parts:
            known.add(path)
    return known


def _plex_genres_by_path(plex_db: Path | None) -> dict[str, set[str]]:
    """Genre tags only — prefer ``_plex_genres_and_ratings`` for shelf moves."""
    genres, _ratings = _plex_genres_and_ratings(plex_db)
    return genres


def _plex_genres_and_ratings(
    plex_db: Path | None,
) -> tuple[dict[str, set[str]], dict[str, str]]:
    """Return (genres_by_path, content_rating_by_path) from the Plex DB."""
    if plex_db is None or not plex_db.exists():
        return {}, {}

    def _read(connection: sqlite3.Connection) -> tuple[dict[str, set[str]], dict[str, str]]:
        # tag_type 1 = genre in Plex.
        rows = connection.execute(
            """
            SELECT mp.file, t.tag
            FROM media_parts mp
            JOIN media_items m ON m.id = mp.media_item_id AND m.deleted_at IS NULL
            JOIN metadata_items mi ON mi.id = m.metadata_item_id AND mi.deleted_at IS NULL
            JOIN taggings tg ON tg.metadata_item_id = mi.id
            JOIN tags t ON t.id = tg.tag_id AND t.tag_type = 1
            WHERE mp.deleted_at IS NULL AND mp.file IS NOT NULL AND t.tag IS NOT NULL
            """
        )
        by_path: dict[str, set[str]] = {}
        for file_path, tag in rows:
            if not file_path or not tag:
                continue
            by_path.setdefault(path_key(file_path), set()).add(str(tag).lower())
        rating_rows = connection.execute(
            """
            SELECT mp.file, mi.content_rating
            FROM media_parts mp
            JOIN media_items m ON m.id = mp.media_item_id AND m.deleted_at IS NULL
            JOIN metadata_items mi ON mi.id = m.metadata_item_id AND mi.deleted_at IS NULL
            WHERE mp.deleted_at IS NULL
              AND mp.file IS NOT NULL
              AND mi.content_rating IS NOT NULL
              AND TRIM(mi.content_rating) != ''
            """
        )
        ratings: dict[str, str] = {}
        for file_path, rating in rating_rows:
            if not file_path or not rating:
                continue
            key = path_key(file_path)
            # First non-empty rating wins; paths rarely join multiple items.
            ratings.setdefault(key, str(rating).strip())
        return by_path, ratings

    try:
        return read_plex(plex_db, _read)
    except (OSError, sqlite3.Error):
        log.warning("could not read Plex genres/ratings", exc_info=True)
        return {}, {}


def _weak_key(copy: Copy) -> tuple | None:
    if copy.kind == "episode" or (copy.season is not None and copy.show):
        show = " ".join(tokenize(cleaned_title(copy.show or "") or (copy.show or "")))
        if not show or copy.season is None or copy.episode is None:
            return None
        return ("episode", show, int(copy.season), int(copy.episode))
    title = " ".join(tokenize(cleaned_title(copy.title or "") or (copy.title or "")))
    if not title:
        return None
    return ("movie", title, copy.year)


def _label_for_path(copies: list[Copy], path: str) -> str | None:
    key = path_key(path)
    for copy in copies:
        if path_key(copy.path) == key:
            return copy.label
    return None


def _bucket_rank(path: str | Path, buckets: dict[str, tuple[Path, ...]]) -> int:
    name = bucket_of(path, buckets)
    if name is None:
        return 99
    try:
        return BUCKET_ORDER.index(name)
    except ValueError:
        log.debug("tidy._bucket_rank: handled ValueError", exc_info=True)
        return 99


def _file_size(path: str | Path) -> int:
    try:
        return int(Path(path).stat().st_size)
    except OSError:
        log.debug("tidy._file_size: handled OSError", exc_info=True)
        return 0


def _unique(paths: list[Path]) -> list[Path]:
    seen = set()
    out = []
    for path in paths:
        key = path_key(path)
        if key in seen:
            continue
        seen.add(key)
        out.append(path)
    return out


def upgrade_replace_paths(states: dict[str, dict]) -> set[str]:
    """Paths currently claimed by the import upgrade flow."""
    active = {"pending", "awaiting_import", "awaiting_plex", "needs_video", "trashing"}
    found = set()
    for state in states.values():
        if state.get("upgrade_status") not in active:
            continue
        replace = state.get("replace_path")
        if replace:
            found.add(path_key(replace))
        for item in state.get("replace_paths") or ():
            if item:
                found.add(path_key(item))
    return found
