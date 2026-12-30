"""Television series identity and year classification.

A year before the first season or episode marker is a classified premiere
year. Any other year in a release or file name stays unclassified: it may
be a premiere year, a broadcast year, or something else. Local library
contents do not decide what an unclassified year means.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from plex_queue.models import Copy
from plex_queue.titles import (
    YEAR,
    parse_request,
    phrase_match,
    series_year,
    title_after_season,
    title_before_season,
    tokenize,
)

MATCH = "match"
MISMATCH = "mismatch"
AMBIGUOUS = "ambiguous"
CONFLICT = "conflict"

IMDB_MISSING = "missing"
IMDB_MALFORMED = "malformed"
IMDB_PRESENT = "present"

_EP_TAIL = re.compile(r"(?i)^(?:e|ep|episode)\s*(\d{1,2})\b")
_TRAILING_TITLE_NOISE = frozenset({
    "complete", "internal", "season", "pack", "proper", "repack",
})


@dataclass(frozen=True)
class ReleaseYears:
    premiere: int | None
    unclassified: frozenset[int]


def classify_release_years(name: str) -> ReleaseYears:
    """Split a release or file name into a premiere year and leftover years."""
    text = str(name or "")
    head = title_before_season(text)
    premiere = series_year(text)
    if head is not None:
        tail = _text_after_season(text)
        unclassified = _years_in(tail)
        return ReleaseYears(premiere, frozenset(unclassified))
    years = _years_in(text)
    if premiere:
        years.discard(premiere)
    return ReleaseYears(premiere, frozenset(years))


def classified_premiere_year(name: str) -> int | None:
    return series_year(name)


def normalize_imdb_id(value: str | None) -> tuple[str | None, str]:
    """Return a canonical tt-id and whether the value is missing, malformed, or present."""
    text = str(value or "").strip().lower()
    if not text:
        return None, IMDB_MISSING
    digits = text[2:] if text.startswith("tt") else text
    if digits.isdigit() and 7 <= len(digits) <= 8:
        return f"tt{digits}", IMDB_PRESENT
    return None, IMDB_MALFORMED


def release_identity(
    request_year: int | None,
    name: str,
    *,
    ledger_year: int | None = None,
    provider_imdb: str | None = None,
    request_imdb: str | None = None,
) -> str:
    """Compare a year-qualified request with a release or torrent name.

    A provider IMDb id corroborates identity only when it equals the
    established series id for the request. A different id is not treated as
    a series mismatch, because the provider may have returned an episode id.
    """
    if not request_year:
        return MATCH
    name_identity = _name_identity(request_year, name)
    if ledger_year:
        ledger_identity = MATCH if ledger_year == request_year else MISMATCH
        if name_identity == MISMATCH and ledger_identity == MATCH:
            return CONFLICT
        if name_identity == MATCH and ledger_identity == MISMATCH:
            return CONFLICT
        if name_identity == MATCH:
            return MATCH
        if ledger_identity == MATCH and name_identity == AMBIGUOUS:
            name_identity = MATCH
        elif ledger_identity == MISMATCH:
            return MISMATCH
    provider_id, provider_state = normalize_imdb_id(provider_imdb)
    request_id, request_state = normalize_imdb_id(request_imdb)
    if provider_state != IMDB_PRESENT or request_state != IMDB_PRESENT:
        return name_identity
    if provider_id == request_id:
        if name_identity == MISMATCH:
            return CONFLICT
        return MATCH
    if name_identity == MATCH:
        # Name confirms the premiere year, but the provider id is not the
        # established series id. That id may be episode-level, so keep the
        # name match rather than inventing a series conflict.
        return MATCH
    return name_identity


def _name_identity(request_year: int, name: str) -> str:
    premiere = classified_premiere_year(name)
    if premiere == request_year:
        return MATCH
    if premiere:
        return MISMATCH
    return AMBIGUOUS


def copy_premiere_years(copy: Copy) -> set[int]:
    """Classified premiere years from folder, index, and filename."""
    years: set[int] = set()
    if copy.path:
        folder = _folder_year(Path(copy.path))
        if folder:
            years.add(folder)
        filename = classified_premiere_year(Path(copy.path).stem)
        if filename:
            years.add(filename)
    if copy.year:
        years.add(copy.year)
    return years


def copy_identity(copy: Copy) -> tuple[int | None, bool]:
    """Return the confirmed premiere year, or mark conflicting metadata."""
    years = copy_premiere_years(copy)
    if len(years) > 1:
        return None, True
    if len(years) == 1:
        return next(iter(years)), False
    return None, False


def copy_match(request_year: int | None, copy: Copy) -> str:
    if not request_year:
        return MATCH
    year, conflict = copy_identity(copy)
    if conflict:
        return CONFLICT
    if year == request_year:
        return MATCH
    if year:
        return MISMATCH
    return AMBIGUOUS


def series_identity_ready(
    request_year: int | None,
    name: str,
    *,
    ledger_year: int | None = None,
    provider_imdb: str | None = None,
    request_imdb: str | None = None,
) -> bool:
    """True when a year-qualified series identity is confirmed and non-conflicting."""
    if not request_year:
        return True
    return release_identity(
        request_year, name,
        ledger_year=ledger_year,
        provider_imdb=provider_imdb,
        request_imdb=request_imdb,
    ) == MATCH


def copy_confirms_series_year(request_year: int | None, copy: Copy | None) -> bool:
    """True when a library copy is confirmed as the requested series."""
    if not request_year:
        return True
    if copy is None:
        return False
    return copy_match(request_year, copy) == MATCH


def replace_path_confirms_series(
    request_year: int | None,
    replace_path: str,
    *,
    library=None,
    title: str = "",
    season: int | None = None,
    episode: int | None = None,
) -> bool:
    """True when a persisted replacement path matches the labeled series release."""
    if not request_year or not replace_path:
        return True
    path = Path(replace_path)
    copy = None
    if library is not None:
        needle = str(path).replace("\\", "/").lower()
        for item in getattr(library, "copies", ()) or ():
            if item.path and item.path.replace("\\", "/").lower() == needle:
                copy = item
                break
    if copy is None and path.exists():
        from plex_queue.library import copy_from_file

        try:
            copy = copy_from_file(path)
        except OSError:
            copy = None
    if copy is None:
        copy = Copy(
            "episode", title or path.stem, None, title or None,
            season, episode, None, str(path),
        )
    if not copy_confirms_series_year(request_year, copy):
        return False
    return release_matches_label(
        title=title,
        season=season,
        episode=episode,
        name=path.stem,
        path=path,
        copy=copy,
    )


def release_matches_label(
    *,
    title: str = "",
    season: int | None = None,
    episode: int | None = None,
    name: str = "",
    path: Path | None = None,
    copy: Copy | None = None,
) -> bool:
    """False when explicit title, season, or episode evidence conflicts with the label."""
    found_titles, found_seasons, found_episodes = _release_markers(name, path, copy)
    if title and found_titles and not _titles_agree(title, found_titles):
        return False
    if season is not None and found_seasons and int(season) not in found_seasons:
        return False
    if season is not None and len(found_seasons) > 1:
        return False
    if episode is not None and found_episodes and int(episode) not in found_episodes:
        return False
    if episode is not None and len(found_episodes) > 1:
        return False
    return True


def _release_markers(
    name: str,
    path: Path | None,
    copy: Copy | None,
) -> tuple[set[str], set[int], set[int]]:
    titles: set[str] = set()
    seasons: set[int] = set()
    episodes: set[int] = set()
    if copy is not None:
        if copy.kind == "episode":
            if copy.show:
                titles.add(str(copy.show))
        elif copy.title:
            titles.add(str(copy.title))
        if copy.season is not None:
            seasons.add(int(copy.season))
        if copy.episode is not None:
            episodes.add(int(copy.episode))
    for text in (name, Path(path).stem if path is not None else ""):
        if not text:
            continue
        parsed = parse_request(text)
        head = title_before_season(text)
        if head:
            titles.add(head)
        if parsed.season is not None:
            seasons.add(int(parsed.season))
        episode = parsed.episode
        if episode is None:
            episode = _episode_from_season_tail(text)
        if episode is not None:
            episodes.add(int(episode))
    if path is not None:
        for parent in Path(path).parents:
            parsed = parse_request(parent.name)
            if parsed.season is not None:
                seasons.add(int(parsed.season))
                break
    return titles, seasons, episodes


def _episode_from_season_tail(text: str) -> int | None:
    """Episode number after Sxx when the name uses S05.E04 or S05 E04."""
    tail = title_after_season(text)
    if not tail:
        return None
    match = _EP_TAIL.match(tail)
    if not match:
        return None
    return int(match.group(1))


def _title_tokens(text: str) -> tuple[str, ...]:
    from plex_queue.place import cleaned_title

    cleaned = cleaned_title(text) or text
    tokens = list(tokenize(cleaned))
    while len(tokens) > 1 and tokens[-1] in _TRAILING_TITLE_NOISE:
        tokens.pop()
    return tuple(tokens)


def _titles_agree(want: str, found: set[str]) -> bool:
    want_tokens = _title_tokens(want)
    if not want_tokens:
        return True
    usable = []
    for item in found:
        tokens = _title_tokens(item)
        if tokens:
            usable.append(tokens)
    if not usable:
        return True
    return all(
        phrase_match(want_tokens, list(tokens)) or phrase_match(tokens, list(want_tokens))
        for tokens in usable
    )


def _folder_year(path: Path) -> int | None:
    from plex_queue.library import _year_from_show_folder

    return _year_from_show_folder(path)


def _text_after_season(text: str) -> str:
    from plex_queue.titles import SEASON_EP, SEASON_ONLY, SEASON_WORD, X_EP

    probe = text.replace(".", " ").replace("_", " ")
    cut = None
    for pattern in (SEASON_EP, X_EP, SEASON_WORD, SEASON_ONLY):
        match = pattern.search(probe)
        if match:
            cut = match.end()
            break
    if cut is None:
        return ""
    return probe[cut:]


def _years_in(text: str) -> set[int]:
    return {int(year) for year in YEAR.findall(str(text or ""))}
