from __future__ import annotations

import logging
import urllib.error
import urllib.parse
from dataclasses import dataclass

from plex_queue.cache import TtlCache
from plex_queue.search import https_get_json_pinned

log = logging.getLogger(__name__)

SUGGEST_HOST = "v3.sg.media-imdb.com"
SUGGEST = f"https://{SUGGEST_HOST}/suggestion/x/"
SHOW_IDS = {"tvseries", "tvminiseries", "tvepisode"}
MOVIE_IDS = {"movie", "tvmovie", "short", "video", "tvspecial"}

# Franchises whose official titles do not all share the same prefix.
KNOWN_COLLECTIONS = {
    ("dark", "knight"): (
        "tt0372784",  # Batman Begins
        "tt0468569",  # The Dark Knight
        "tt1345836",  # The Dark Knight Rises
    ),
    ("batman", "dark", "knight"): (
        "tt0372784",
        "tt0468569",
        "tt1345836",
    ),
    ("before",): (
        "tt0107048",  # Before Sunrise
        "tt0381681",  # Before Sunset
        "tt2209418",  # Before Midnight
    ),
    ("cornetto"): (
        "tt0372863",  # Shaun of the Dead
        "tt0425112",  # Hot Fuzz
        "tt1637725",  # The World's End
    ),
    ("three", "flavours", "cornetto"): (
        "tt0372863",
        "tt0425112",
        "tt1637725",
    ),
    # Titles are "The Bourne …" except the 2016 entry "Jason Bourne".
    ("bourne",): (
        "tt0258463",  # The Bourne Identity
        "tt0372183",  # The Bourne Supremacy
        "tt0440963",  # The Bourne Ultimatum
        "tt1194173",  # The Bourne Legacy
        "tt1232829",  # Jason Bourne
    ),
    ("jason", "bourne"): (
        "tt0258463",
        "tt0372183",
        "tt0440963",
        "tt1194173",
        "tt1232829",
    ),
}


@dataclass(frozen=True)
class Identity:
    imdb_id: str
    title: str
    year: int | None
    kind: str


_IMDB_CACHE: TtlCache[Identity] = TtlCache(900)


def fetch_collection(name: str, timeout: int = 20, lookup=None) -> list[Identity]:
    """Movies in this franchise, oldest first.

    Uses a small map when titles do not share a prefix (Dark Knight, Bourne,
    Cornetto), otherwise keeps IMDB suggestion rows whose titles start with
    the query. If a multi-word query only finds one hit, retries with the last
    word so "jason bourne" still finds "The Bourne Identity".
    """
    from plex_queue.titles import tokenize

    resolve = lookup or fetch_imdb
    known = known_collection(name, resolve, timeout=timeout)
    if known:
        return known
    rows = suggest_rows(name, timeout=timeout)
    found = collection_from_rows(name, rows)
    words = tokenize(name)
    if len(found) <= 1 and len(words) > 1:
        short = words[-1]
        wider = collection_from_rows(short, suggest_rows(short, timeout=timeout))
        if len(wider) > len(found):
            return wider
    return found


def known_collection(name: str, lookup, timeout: int = 20) -> list[Identity]:
    from plex_queue.titles import tokenize

    key = tuple(tokenize(name))
    ids = KNOWN_COLLECTIONS.get(key)
    if not ids:
        return []
    found = []
    seen = set()
    for imdb_id in ids:
        if imdb_id in seen:
            continue
        try:
            identity = lookup(imdb_id, timeout=timeout)
        except TypeError:
            log.debug("imdb.known_collection: handled TypeError", exc_info=True)
            identity = lookup(imdb_id)
        if identity is None or identity.kind != "movie":
            continue
        seen.add(imdb_id)
        found.append(identity)
    found.sort(key=lambda item: (item.year or 0, item.title.casefold()))
    return found


def suggest_rows(name: str, timeout: int = 20) -> list[dict]:
    safe = urllib.parse.quote(name.strip().lower())
    data = _imdb_get_json(SUGGEST + safe + ".json", timeout=timeout)
    return list(data.get("d") or [])


def collection_from_rows(name: str, rows: list[dict]) -> list[Identity]:
    from plex_queue.titles import franchise_match, tokenize

    query = tokenize(name)
    found = []
    seen = set()
    for row in rows:
        if str(row.get("qid") or "").lower() != "movie":
            continue
        imdb_id = str(row.get("id") or "").lower()
        title = str(row.get("l") or "").strip()
        year = _year(row.get("y"))
        if not imdb_id.startswith("tt") or not title or not year or imdb_id in seen:
            continue
        if not franchise_match(query, tokenize(title)):
            continue
        seen.add(imdb_id)
        found.append(Identity(imdb_id, title, year, "movie"))
    found.sort(key=lambda item: (item.year or 0, item.title.casefold()))
    return found


def suggest_identities(
    text: str,
    timeout: int = 20,
    rows: list[dict] | None = None,
    *,
    limit: int = 5,
) -> list[Identity]:
    """Up to ``limit`` IMDB movie/show matches for a bare title query.

    Ranked exact token match first, then newer year, then title. Empty when the
    query is too short, nothing matches, or suggestions cannot be reached.
    """
    from plex_queue.titles import is_year, parse_request, phrase_match, tokenize

    parsed = parse_request(text)
    tokens = [token for token in parsed.tokens if not is_year(token)]
    if len("".join(tokens)) < 3:
        return []
    if rows is None:
        try:
            rows = suggest_rows(" ".join(tokens), timeout=timeout)
        except (OSError, urllib.error.URLError, TimeoutError):
            log.warning("imdb.suggest_identities: handled (OSError, urllib.error.URLError, TimeoutError)", exc_info=True)
            return []
    scored: list[tuple[tuple, Identity]] = []
    seen: set[str] = set()
    for row in rows:
        title = str(row.get("l") or "").strip()
        kind = _kind(row)
        imdb_id = str(row.get("id") or "").lower()
        if not title or not kind:
            continue
        if not imdb_id.startswith("tt"):
            # Suggestion rows sometimes omit id; synthesize a stable key later.
            imdb_id = ""
        title_tokens = tokenize(title)
        if not phrase_match(tokens, title_tokens):
            continue
        year = _year(row.get("y"))
        if parsed.year and year and year != parsed.year:
            continue
        if not imdb_id:
            # Keep unscoped rows usable for kind inference only when an id exists
            # in real IMDB payloads; skip id-less rows for identity picks.
            continue
        if imdb_id in seen:
            continue
        seen.add(imdb_id)
        title_words = [token for token in title_tokens if not is_year(token)]
        exact = title_words == tokens
        identity = Identity(imdb_id, title, year, kind)
        # exact first (False < True when negated), newer year, title.
        scored.append(
            ((0 if exact else 1, -(year or 0), title.casefold(), imdb_id), identity)
        )
    scored.sort(key=lambda item: item[0])
    cap = max(1, min(5, int(limit)))
    return [identity for _key, identity in scored[:cap]]


def format_title_picks(options: list[Identity] | tuple[Identity, ...]) -> str:
    """Numbered list asking the user to reply with 1–N."""
    items = list(options)[:5]
    if not items:
        return ""
    lines = [f"Which did you mean? Reply with 1-{len(items)}:"]
    for index, item in enumerate(items, start=1):
        year = f" ({item.year})" if item.year else ""
        label = "TV show" if item.kind == "show" else "movie"
        lines.append(f"{index}. {item.title}{year} — {label}")
    return "\n".join(lines)


def infer_kind(text: str, timeout: int = 20, rows: list[dict] | None = None) -> str | None:
    """Movie or show when IMDB has one clear kind among title matches.

    Returns None when movie and show both match, nothing matches, or the
    suggestion service cannot be reached. Callers then ask the user.
    """
    from plex_queue.titles import is_year, parse_request, phrase_match, tokenize

    parsed = parse_request(text)
    if parsed.kind in {"movie", "show"}:
        return parsed.kind
    tokens = [token for token in parsed.tokens if not is_year(token)]
    if len("".join(tokens)) < 3:
        return None
    if rows is None:
        try:
            rows = suggest_rows(" ".join(tokens), timeout=timeout)
        except (OSError, urllib.error.URLError, TimeoutError):
            log.warning("imdb.infer_kind: handled (OSError, urllib.error.URLError, TimeoutError)", exc_info=True)
            return None
    # Prefer kinds from exact title matches when any exist (same as before).
    matches: list[tuple[bool, str]] = []
    for row in rows:
        title = str(row.get("l") or "").strip()
        kind = _kind(row)
        if not title or not kind:
            continue
        title_tokens = tokenize(title)
        if not phrase_match(tokens, title_tokens):
            continue
        year = _year(row.get("y"))
        if parsed.year and year and year != parsed.year:
            continue
        title_words = [token for token in title_tokens if not is_year(token)]
        matches.append((title_words == tokens, kind))
    if not matches:
        return None
    exact = [kind for is_exact, kind in matches if is_exact]
    pool = exact or [kind for _exact, kind in matches]
    kinds = set(pool)
    if len(kinds) == 1:
        return pool[0]
    return None


def fetch_imdb(imdb_id: str, timeout: int = 20) -> Identity | None:
    wanted = imdb_id.lower()
    cached = _IMDB_CACHE.get(wanted)
    if cached is not None:
        return cached
    safe = urllib.parse.quote(wanted)
    data = _imdb_get_json(SUGGEST + safe + ".json", timeout=timeout)
    for row in data.get("d") or []:
        if str(row.get("id") or "").lower() != wanted:
            continue
        title = str(row.get("l") or "").strip()
        kind = _kind(row)
        if not title or not kind:
            return None
        identity = Identity(wanted, title, _year(row.get("y")), kind)
        _IMDB_CACHE.set(wanted, identity)
        return identity
    return None


def _imdb_get_json(url: str, timeout: int = 20) -> dict:
    """Fetch IMDB suggestion JSON with DNS pinning to a public IP only."""
    host = urllib.parse.urlparse(url).hostname or ""
    if host.lower() != SUGGEST_HOST:
        raise urllib.error.URLError(f"imdb host not allowed: {host}")
    data = https_get_json_pinned(url, timeout=timeout, label="imdb")
    if not isinstance(data, dict):
        return {}
    return data


def _kind(row: dict) -> str | None:
    qid = str(row.get("qid") or "").lower()
    if qid in SHOW_IDS:
        return "show"
    if qid in MOVIE_IDS:
        return "movie"
    label = str(row.get("q") or "").lower()
    if "series" in label or label.startswith("tv "):
        return "show"
    if "feature" in label or "movie" in label:
        return "movie"
    return None


def _year(value) -> int | None:
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None
