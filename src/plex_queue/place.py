from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from plex_queue.titles import (
    ALL_SEASONS,
    ARTICLES,
    EP_WORD,
    IMDB_ID,
    IMDB_URL,
    KIND_BEFORE_SEASON,
    LEADING_KIND,
    CLEAN_TAGS,
    CLEAN_TITLE_KEEP,
    QUERY_TAGS,
    RESOLUTION_NUMBERS,
    SOFT_TITLE_PAIRS,
    SOFT_TITLE_TAGS,
    YEAR_TITLE_NOISE,
    SEASON_EP,
    SEASON_ONLY,
    SEASON_WORD,
    TAGS,
    RELEASE_CODEC_TAGS,
    TRACKER_SITES,
    TRACKER_TLDS,
    TRAILING_ALL_KIND,
    TRAILING_ALL_SEASONS,
    TRAILING_MOVIE,
    TRAILING_SET_MOVIE,
    TRAILING_SET_SHOW,
    TRAILING_SHOW,
    X_EP,
    YEAR,
    _set_subject,
    is_release_only_label,
    is_year,
    parse_request,
    series_year,
    title_before_season,
    unwrap_user_cue_brackets,
)
from plex_queue.identity import classified_premiere_year

log = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".m2ts"}
SUBTITLE_EXTENSIONS = {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt"}
SPECIAL = ("kid", "anime", "christmas", "documentar", "standup", "workout", "pwnage")
# Folder names that never name a bundled theatrical movie inside a show pack.
_GENERIC_PACK_DIR = re.compile(
    r"^(?:series|seasons?|season\s*\d+|s\d{1,2}|extras?|bonus|featurettes?|"
    r"samples?|subs?|subtitles?|proof|screens?)$",
    re.IGNORECASE,
)
_MOVIE_WORD = re.compile(r"\b(?:movies?|films?)\b", re.IGNORECASE)
# Parent folders that hold bonus clips, not main-feature / episode video.
_PACK_EXTRA_DIR = re.compile(
    r"^(?:extras?|bonus|featurettes?|samples?|trailers?|proof|screens?)$",
    re.IGNORECASE,
)

@dataclass(frozen=True)
class RemoteFile:
    path: str
    size: int


@dataclass(frozen=True)
class Download:
    hash: str
    name: str
    save_path: str
    files: tuple[RemoteFile, ...]


@dataclass(frozen=True)
class Label:
    kind: str
    title: str
    year: int | None = None
    season: int | None = None
    episode: int | None = None


@dataclass(frozen=True)
class CopyJob:
    remote: str
    local: Path
    size: int


@dataclass(frozen=True)
class SpaceReport:
    root: Path | None
    lines: tuple[str, ...]


def general_dirs(roots, kind: str) -> tuple[Path, ...]:
    needle = "movie" if kind == "movie" else "show"
    chosen = []
    for root in roots:
        name = str(root).lower()
        leaf = Path(root).name.lower()
        if needle not in leaf or any(word in name for word in SPECIAL):
            continue
        chosen.append(Path(root))
    return tuple(chosen)


def cleaned_title(text: str) -> str:
    work = text.strip()
    suffix = Path(work).suffix.lower()
    if suffix in VIDEO_EXTENSIONS or suffix in SUBTITLE_EXTENSIONS:
        work = work[: -len(suffix)]
    work = IMDB_URL.sub(" ", work)
    work = IMDB_ID.sub(" ", work)
    # Unwrap guest kind/season brackets before deleting release-group brackets.
    work = unwrap_user_cue_brackets(work)
    leading_pack = ALL_SEASONS.match(work)
    if leading_pack:
        work = leading_pack.group(1).strip()
        work = TRAILING_SET_SHOW.sub("", work)
        work = TRAILING_SET_MOVIE.sub("", work)
    work = TRAILING_ALL_KIND.sub(" ", work)
    work = TRAILING_ALL_SEASONS.sub(" ", work)
    # Mirror parse_request rescue: "watch all of the office all tv shows".
    embedded = re.search(r"(?i)\b((?:all|every)\s+of\s+.+)$", work)
    if embedded:
        subject, _ = _set_subject(embedded.group(1).strip())
        if subject:
            work = subject
    work = LEADING_KIND.sub(" ", work)
    work = TRAILING_MOVIE.sub(" ", work)
    work = TRAILING_SHOW.sub(" ", work)
    work = KIND_BEFORE_SEASON.sub(" ", work)
    work = SEASON_EP.sub(" ", work)
    work = X_EP.sub(" ", work)
    work = SEASON_WORD.sub(" ", work)
    work = EP_WORD.sub(" ", work)
    work = SEASON_ONLY.sub(" ", work)
    # Keep a bare year title (the film "2012") if stripping years would empty it.
    year_tokens = YEAR.findall(work)
    year_as_title = bool(re.match(r"\d{4}\b", work.strip()))
    work = YEAR.sub(" ", work)
    # Drop release-group brackets like [eztv.re] before tokenizing.
    work = re.sub(r"\[[^\]]*\]", " ", work)
    work = re.sub(r"\{[^}]*\}", " ", work)
    # Release size tags (1400MB) and glued/spaced audio (DD5.1 / DD 5 1).
    work = re.sub(r"(?i)\b\d+\s*m(?:i)?b\b", " ", work)
    # DD5.1 or hybrid "DD5 1" left after a size token.
    work = re.sub(
        r"(?i)\b(?:dd|ddp|dts|aac|ac3)\d+(?:\.\d+|\s+\d+)?\b", " ", work,
    )
    work = re.sub(
        r"(?i)\b(?:dd|ddp|dts|aac|ac3)\s+\d+(?:\s*[.\s]\s*\d+)?\b", " ", work,
    )
    # Standalone channel layouts only — not title decimals like 3.10 To Yuma.
    work = re.sub(r"\b(?:[257]\.1|2\.0)\b", " ", work)
    work = re.sub(r"[._]+", " ", work)
    # (token, kind): keep | tag | drop. Trailing tags (WEB/PROPER/…) strip;
    # leading/embedded tags that double as title words (Cut, Web, …) stay.
    classified: list[tuple[str, str]] = []
    for word in work.split():
        token = word.strip(" -()[]")
        if not token:
            continue
        lower = token.lower()
        if lower in CLEAN_TAGS or f".{lower}" in VIDEO_EXTENSIONS:
            classified.append((token, "tag" if lower in CLEAN_TAGS else "drop"))
            continue
        # Codec/audio plus release group: x265-RARBG, DTS-JYK, AAC-FOO.
        # Only codec-ish TAGS — not "pack"/"internal" title compounds.
        parts = [part for part in re.split(r"[-]+", lower) if part]
        if len(parts) > 1 and any(part in RELEASE_CODEC_TAGS for part in parts):
            classified.append((token, "drop"))
            continue
        if parts and all(part in CLEAN_TAGS or part.isdigit() for part in parts):
            # Keep theatrical sequel numbers and title numbers (1408, 237).
            if (
                len(parts) == 1
                and parts[0].isdigit()
                and not is_year(parts[0])
                and parts[0] not in RESOLUTION_NUMBERS
            ):
                classified.append((token, "keep"))
                continue
            classified.append((token, "drop"))
            continue
        if SEASON_ONLY.fullmatch(token):
            classified.append((token, "drop"))
            continue
        classified.append((token, "keep"))
    seq = [(token, kind) for token, kind in classified if kind != "drop"]
    # Split into non-tag head + trailing tag run.
    index = len(seq)
    while index > 0 and seq[index - 1][1] == "tag":
        index -= 1
    head, run = seq[:index], seq[index:]
    head_has_content = any(token.lower() not in ARTICLES for token, _kind in head)
    if run:
        soft: list[tuple[str, str]] = []
        for token, _kind in run:
            lower = token.lower()
            if lower not in SOFT_TITLE_TAGS:
                break
            if soft and soft[-1][0].lower() == lower:
                continue
            soft.append((token, "tag"))

        def _keep_soft_ending(
            head_tokens: list[tuple[str, str]],
            soft_tokens: list[tuple[str, str]],
            *,
            soft_is_title: bool,
        ) -> list[tuple[str, str]]:
            """Keep cut; keep web for known pairs. Soft-run pairs only if title."""
            if not soft_tokens:
                return head_tokens
            first = soft_tokens[0][0].lower()
            # Directors.Cut as the whole title — not Alien.Directors.Cut.
            if soft_is_title and len(soft_tokens) >= 2:
                pair = (soft_tokens[0][0].lower(), soft_tokens[1][0].lower())
                if pair in SOFT_TITLE_PAIRS:
                    return head_tokens + soft_tokens[:2]
            if first == "cut":
                return head_tokens + soft_tokens[:1]
            if head_tokens:
                head_word = re.sub(
                    r"['’]", "", head_tokens[-1][0].lower(),
                )
                if (head_word, first) in SOFT_TITLE_PAIRS:
                    return head_tokens + soft_tokens[:1]
            if soft_is_title and first in SOFT_TITLE_TAGS:
                return head_tokens + soft_tokens[:1]
            return head_tokens

        if not soft:
            seq = head
        elif not head_has_content:
            # Directors.Cut / The.Web — soft tags are the title.
            seq = _keep_soft_ending(head, soft, soft_is_title=True)
        else:
            # Planes.WEB drops source web; Final.Cut / Deep.Web keep;
            # Alien.Directors.Cut drops the edition suffix.
            seq = _keep_soft_ending(head, soft, soft_is_title=False)
    else:
        seq = head
    kept = [token for token, _kind in seq]
    # Drop "www Site tld" / "Site tld" prefixes only (not title words like Me/To).
    while kept:
        head_tok = kept[0].lower()
        if head_tok == "www" and len(kept) >= 2:
            kept.pop(0)
            kept.pop(0)  # site label
            if kept and kept[0].lower() in TRACKER_TLDS:
                kept.pop(0)
            continue
        if head_tok in TRACKER_SITES:
            kept.pop(0)
            if kept and kept[0].lower() in TRACKER_TLDS:
                kept.pop(0)
            continue
        # Indexer hex ids like "3b67ad Title" (require a digit so "facade" stays).
        if re.fullmatch(r"(?i)(?=.*[0-9])[a-f0-9]{6,12}", head_tok):
            kept.pop(0)
            continue
        break
    # Year-as-title only when the release name starts with the year ("2012.WEB").
    _year_noise = CLEAN_TAGS | CLEAN_TITLE_KEEP | ARTICLES | YEAR_TITLE_NOISE
    if year_as_title and year_tokens and (
        not kept or all(token.lower() in _year_noise for token in kept)
    ):
        kept = [year_tokens[0]]
    title = " ".join(kept)
    title = re.sub(r"\(\s*\)", " ", title)
    title = re.sub(r"\s+", " ", title).strip(" -")
    return title


def safe_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]', "", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        return "untitled"
    return cleaned


def safe_filename(name: str) -> str:
    return safe_name(Path(name).stem) + Path(name).suffix


def safe_relative(relative: str) -> str | None:
    """Torrent-relative path that cannot escape the download folder."""
    text = relative.replace("\\", "/").strip()
    if not text or text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return None
    parts = []
    for part in text.split("/"):
        if part in {"", "."}:
            continue
        if part == ".." or ":" in part:
            return None
        parts.append(part)
    if not parts:
        return None
    return "/".join(parts)


def confined(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        log.debug("place.confined: handled (OSError, ValueError)", exc_info=True)
        return False
    return True


def under_roots(path: Path, roots: list[Path] | tuple[Path, ...]) -> bool:
    """True when path resolves under any configured library root."""
    for root in roots:
        if confined(path, Path(root)):
            return True
    return False


def gb(amount: int) -> str:
    return f"{amount / 1024 ** 3:.1f} GB"


def is_complete(state: str, progress: float) -> bool:
    """True when Deluge has the full payload ready to copy off the VM.

    Deluge often leaves finished torrents in Queued at 100% (not Seeding).
    /done already treats those as finished; import must too.
    """
    label = state.lower()
    if progress < 99.9:
        return False
    # Still working on the data — wait for a settled finished state.
    if label in {"downloading", "checking", "allocating", "moving", "error"}:
        return False
    return True


def survey(roots, needed: int, margin: int, free_of) -> SpaceReport:
    lines = []
    best: Path | None = None
    best_free = -1
    for root in roots:
        path = Path(root)
        try:
            if not path.exists():
                lines.append(f"{path}: not connected")
                continue
            free = int(free_of(path))
        except OSError:
            log.debug("place.survey: handled OSError", exc_info=True)
            lines.append(f"{path}: not connected")
            continue
        lines.append(f"{path}: {gb(free)} free")
        if free >= needed + margin and free > best_free:
            best = path
            best_free = free
    return SpaceReport(best, tuple(lines))


def movie_folder(label: Label) -> str:
    title = safe_name(label.title)
    if label.year:
        return f"{title} ({label.year})"
    return title


def infer_show_year(
    name: str,
    title: str = "",
    roots: tuple[Path, ...] | list[Path] | None = None,
    known_years: set[int] | None = None,
) -> int | None:
    """Premiere year only when the release classifies one. Trailing years stay unknown."""
    del title, roots, known_years
    return classified_premiere_year(name)


def show_folder(
    label: Label,
    root: Path | None = None,
    roots: tuple[Path, ...] | list[Path] | None = None,
    allow_yearless: bool = True,
) -> str:
    """Show library folder without a leftover S01 from a season pack name."""
    title = cleaned_title(label.title) or label.title
    folder = safe_name(title)
    if not label.year:
        return folder
    yeared = safe_name(f"{folder} ({label.year})")
    search_roots = [Path(item) for item in (roots or ())]
    if root is not None and Path(root) not in search_roots:
        search_roots.append(Path(root))
    if search_roots:
        if any((item / yeared).is_dir() for item in search_roots):
            return yeared
        sibling = False
        for item in search_roots:
            if not item.is_dir():
                continue
            try:
                names = [child.name for child in item.iterdir() if child.is_dir()]
            except OSError:
                continue
            prefix = f"{folder} (".casefold()
            if any(
                name.casefold().startswith(prefix) and name.endswith(")")
                and name[name.rfind("(") + 1:-1].isdigit()
                for name in names
            ):
                sibling = True
                break
        if (
            allow_yearless
            and not sibling
            and any((item / folder).is_dir() for item in search_roots)
        ):
            return folder
    return yeared


def video_destination(
    label: Label,
    relative: str,
    root: Path,
    roots: tuple[Path, ...] | list[Path] | None = None,
    allow_yearless: bool = True,
) -> Path | None:
    name = safe_filename(Path(relative).name)
    parsed = parse_request(relative.replace("\\", " ").replace("/", " "))
    if label.kind == "movie":
        return root / movie_folder(label) / name
    season = parsed.season if parsed.season is not None else label.season
    if season is None:
        return None
    episode = parsed.episode if parsed.episode is not None else label.episode
    folder = show_folder(label, root, roots, allow_yearless=allow_yearless)
    filename = name
    if episode and parsed.episode is None:
        filename = f"{folder} S{season:02d}E{episode:02d}{Path(name).suffix}"
    return root / folder / f"Season {season:02d}" / filename


def is_bundled_movie(relative: str) -> bool:
    """True when a path inside a show pack looks like a theatrical movie file.

    Conservative: needs a movie/film word and no season/episode markers, so a
    random special episode is not yanked onto the movie shelf.
    """
    text = relative.replace("\\", "/").replace("/", " ")
    parsed = parse_request(text)
    if parsed.season is not None or parsed.episode is not None:
        return False
    return bool(_MOVIE_WORD.search(text))


def bundled_movie_label(relative: str) -> Label:
    """Build a movie Label from a bundled theatrical file path."""
    path = Path(relative.replace("\\", "/"))
    candidates: list[str] = []
    for part in reversed(path.parts[:-1]):
        if _GENERIC_PACK_DIR.match(part.strip()):
            continue
        candidates.append(part)
        break
    candidates.append(path.stem)
    for raw in candidates:
        years = YEAR.findall(raw)
        year = int(years[-1]) if years else None
        work = re.sub(r"[._]+", " ", raw)
        work = YEAR.sub(" ", work)
        work = re.sub(r"\[[^\]]*\]", " ", work)
        work = re.sub(r"\{[^}]*\}", " ", work)
        kept = []
        for word in work.split():
            token = word.strip(" -()")
            if not token:
                continue
            lower = token.lower()
            if lower in TAGS or lower in RESOLUTION_NUMBERS:
                continue
            kept.append(token)
        title = re.sub(r"\s+", " ", " ".join(kept)).strip(" -")
        if title:
            return Label("movie", title, year)
    return Label("movie", safe_name(path.stem), None)


def detect_show_pack_label(
    download: Download,
    preferred_title: str | None = None,
) -> Label | None:
    """Return a show Label when the finished files are clearly TV episodes.

    Used when a torrent was labeled movie (or unlabeled) but the payload has
    ``SxxExx`` episode files — e.g. "The Offer" season pack queued as a movie.
    Bonus/extras clips and season-only paths do not count. Every counted video
    must be a real episode (season >= 1), so a feature plus flat ``S00`` /
    ``SxxExx`` bonuses cannot flip a movie into Shows.
    """
    videos: list[RemoteFile] = []
    for item in download.files:
        if _extra(item.path) or _under_pack_extra_dir(item.path):
            continue
        if Path(item.path).suffix.lower() in VIDEO_EXTENSIONS:
            videos.append(item)
    if not videos:
        return None

    episode_rows: list[tuple[RemoteFile, object]] = []
    for item in videos:
        text = item.path.replace("\\", " ").replace("/", " ")
        parsed = parse_request(text)
        # Require SxxExx with season >= 1 (not specials-only / bare Sxx).
        if (
            parsed.season is not None
            and parsed.episode is not None
            and int(parsed.season) >= 1
        ):
            episode_rows.append((item, parsed))
    if not episode_rows:
        return None
    # Every counted video must be an episode — no mixed feature/bonus packs.
    if len(episode_rows) != len(videos):
        return None

    show_title = ""
    preferred = " ".join(str(preferred_title or "").split())
    if preferred:
        cleaned = cleaned_title(preferred) or preferred
        if cleaned and not is_release_only_label(cleaned):
            show_title = cleaned
    if not show_title:
        for item, _parsed in episode_rows:
            head = title_before_season(Path(item.path).stem)
            if not head or is_release_only_label(head):
                continue
            cleaned = cleaned_title(head) or head
            if cleaned and not is_release_only_label(cleaned):
                show_title = cleaned
                break
    if not show_title:
        show_title = cleaned_title(download.name) or download.name
        # Download name may still be a release string; require a usable head.
        head = title_before_season(show_title) or show_title
        show_title = cleaned_title(head) or head
        if not show_title or is_release_only_label(show_title):
            return None

    seasons = {
        int(parsed.season)
        for _item, parsed in episode_rows
        if getattr(parsed, "season", None) is not None
    }
    season = next(iter(seasons)) if len(seasons) == 1 else None
    return Label("show", show_title, series_year(download.name), season, None)


def _under_pack_extra_dir(path: str) -> bool:
    """True when any parent folder is Extras/Bonus/Featurettes (etc.)."""
    parts = Path(str(path).replace("\\", "/")).parts
    if len(parts) < 2:
        return False
    return any(_PACK_EXTRA_DIR.match(part.strip()) for part in parts[:-1])


def pack_file_groups(
    download: Download,
    label: Label,
) -> list[tuple[Label, tuple[RemoteFile, ...]]]:
    """Split a show pack into episode + bundled-movie groups when both exist.

    Pure show or pure movie torrents stay one group with the original label.
    A movie label is overridden when the files are clearly a TV season pack.
    Subtitle sidecars stay with the video stem they match.
    """
    if label.kind == "movie":
        show_label = detect_show_pack_label(
            download, preferred_title=label.title,
        )
        if show_label is None:
            return [(label, download.files)]
        label = show_label
    if label.kind != "show":
        return [(label, download.files)]

    videos: list[RemoteFile] = []
    subtitles: list[RemoteFile] = []
    for item in download.files:
        if _extra(item.path):
            continue
        if safe_relative(item.path) is None:
            # plan() will report the escape; keep one group so that path runs.
            return [(label, download.files)]
        suffix = Path(item.path).suffix.lower()
        if suffix in VIDEO_EXTENSIONS:
            videos.append(item)
        elif suffix in SUBTITLE_EXTENSIONS:
            subtitles.append(item)

    movie_videos = [item for item in videos if is_bundled_movie(item.path)]
    episode_videos = [item for item in videos if not is_bundled_movie(item.path)]
    if not movie_videos or not episode_videos:
        return [(label, download.files)]

    grouped: list[tuple[Label, list[RemoteFile]]] = [(label, list(episode_videos))]
    movies_by_key: dict[tuple[str, int | None], tuple[Label, list[RemoteFile]]] = {}
    for item in movie_videos:
        movie_label = bundled_movie_label(item.path)
        key = (movie_label.title.casefold(), movie_label.year)
        if key not in movies_by_key:
            movies_by_key[key] = (movie_label, [])
        movies_by_key[key][1].append(item)
    grouped.extend(movies_by_key.values())

    video_stems: list[tuple[str, int]] = []
    for index, (_group_label, items) in enumerate(grouped):
        for item in items:
            video_stems.append((Path(item.path).stem.lower(), index))
    for sub in subtitles:
        sub_stem = Path(sub.path).stem.lower()
        index = next(
            (
                owner
                for video_stem, owner in video_stems
                if sub_stem == video_stem or sub_stem.startswith(video_stem + ".")
            ),
            None,
        )
        # Pack-level sidecars without a matching stem follow the show group.
        if index is None:
            index = 0
        grouped[index][1].append(sub)

    return [(group_label, tuple(items)) for group_label, items in grouped]


DEFAULT_DOWNLOAD_ROOTS = ("/home/ttt/Downloads",)


def plan(
    download: Download,
    label: Label,
    root: Path,
    download_roots: tuple[str, ...] | list[str] | None = None,
    files: tuple[RemoteFile, ...] | list[RemoteFile] | None = None,
    library_roots: tuple[Path, ...] | list[Path] | None = None,
    allow_yearless: bool = True,
) -> tuple[list[CopyJob], str | None]:
    roots = tuple(download_roots) if download_roots is not None else DEFAULT_DOWNLOAD_ROOTS
    videos = []
    subtitles = []
    source = download.files if files is None else files
    for item in source:
        # Skip sample/trailer stems and Extras/Bonus/Featurettes folders —
        # those must not block season placement or land in Season NN.
        if _extra(item.path) or _under_pack_extra_dir(item.path):
            continue
        if safe_relative(item.path) is None:
            return [], (
                f"Finished, but a file path in {download.name} leaves the download folder, "
                "so I did not copy it."
            )
        suffix = Path(item.path).suffix.lower()
        if suffix in VIDEO_EXTENSIONS:
            videos.append(item)
        elif suffix in SUBTITLE_EXTENSIONS:
            subtitles.append(item)
    if not videos:
        return [], f"Finished, but {download.name} has no video file to move."
    if safe_save_path(download.save_path, roots) is None:
        return [], (
            f"Finished, but the Deluge folder for {download.name} is outside the download root, "
            "so I did not copy it."
        )
    root = Path(root)
    jobs = []
    stems = {}
    for video in videos:
        dest = video_destination(
            label, video.path, root, library_roots, allow_yearless=allow_yearless,
        )
        if dest is None:
            return [], (
                f"I know {label.title} is a show, but not which season "
                f"{Path(video.path).name} belongs in."
            )
        remote = remote_join(download.save_path, video.path, roots)
        if remote is None:
            return [], (
                f"Finished, but a file path in {download.name} leaves the download folder, "
                "so I did not copy it."
            )
        jobs.append(CopyJob(remote, dest, video.size))
        stems[Path(video.path).stem.lower()] = dest.parent
    parents = {job.local.parent for job in jobs}
    only = next(iter(parents)) if len(parents) == 1 else None
    for sub in subtitles:
        folder = stems.get(Path(sub.path).stem.lower()) or only
        if folder is None:
            continue
        remote = remote_join(download.save_path, sub.path, roots)
        if remote is None:
            continue
        jobs.append(CopyJob(remote, folder / safe_filename(Path(sub.path).name), sub.size))
    for job in jobs:
        if not confined(job.local, root):
            return [], f"Refusing to write outside {root}."
    return jobs, None

def safe_save_path(save_path: str, allowed_roots: tuple[str, ...] | list[str] | None = None) -> str | None:
    """Absolute download folder that cannot climb with .. segments."""
    text = save_path.replace("\\", "/").strip()
    windows = len(text) >= 3 and text[1] == ":" and text[0].isalpha() and text[2] == "/"
    if windows:
        drive = text[0].upper() + ":"
        rest = text[2:]
    elif text.startswith("/") and not text.startswith("//"):
        drive = ""
        rest = text
    else:
        return None
    parts = []
    for part in rest.split("/"):
        if part in {"", "."}:
            continue
        if part == ".." or ":" in part:
            return None
        parts.append(part)
    if not parts:
        return None
    base = f"{drive}/{'/'.join(parts)}" if drive else "/" + "/".join(parts)
    roots = [root.replace("\\", "/").rstrip("/") for root in (allowed_roots or ()) if root]
    if windows:
        base = _canonical_windows_download_path(base)
        roots = [_canonical_windows_download_path(root) for root in roots]
    # Fail closed: a caller that forgets roots must not skip the prefix check.
    if not roots:
        return None
    if not any(_under_download_root(base, root) for root in roots):
        return None
    return base


def _canonical_windows_download_path(path: str) -> str:
    """Collapse subst/mapped-drive aliases so local Deluge paths still match."""
    text = (path or "").replace("\\", "/").rstrip("/")
    if not (len(text) >= 2 and text[1] == ":" and text[0].isalpha()):
        return text
    try:
        from plex_queue.sidecars import final_path

        return str(final_path(Path(text))).replace("\\", "/").rstrip("/")
    except OSError:
        return text


def _under_download_root(path: str, root: str) -> bool:
    left = path.replace("\\", "/").rstrip("/")
    right = root.replace("\\", "/").rstrip("/")
    if len(left) >= 2 and left[1] == ":":
        left = left.casefold()
    if len(right) >= 2 and right[1] == ":":
        right = right.casefold()
    return left == right or left.startswith(right + "/")


def remote_join(
    save_path: str,
    relative: str,
    allowed_roots: tuple[str, ...] | list[str] | None = None,
) -> str | None:
    roots = DEFAULT_DOWNLOAD_ROOTS if allowed_roots is None else tuple(allowed_roots)
    clean = safe_relative(relative)
    base = safe_save_path(save_path, roots)
    if clean is None or base is None:
        return None
    return f"{base}/{clean}"


def common_parent(paths: list[Path]) -> Path:
    shared: list[str] = []
    for group in zip(*(path.parts for path in paths)):
        if len(set(group)) != 1:
            break
        shared.append(group[0])
    if not shared:
        return paths[0]
    return Path(*shared)


def parse_finished(status: dict) -> tuple[list[Download], set[str]]:
    finished = []
    hashes = set()
    for info_hash, fields in status.items():
        if not isinstance(fields, dict):
            continue
        digest = _field(fields, "hash") or _text(info_hash)
        digest = digest.lower()
        hashes.add(digest)
        name = _field(fields, "name")
        state = _field(fields, "state")
        progress = float(_field(fields, "progress") or 0)
        if not is_complete(state, progress):
            continue
        files = []
        for item in fields.get("files") or fields.get(b"files") or []:
            if not isinstance(item, dict):
                continue
            path = _field(item, "path").replace("\\", "/")
            size = int(_field(item, "size") or 0)
            if path and size > 0:
                files.append(RemoteFile(path, size))
        finished.append(Download(digest, name, _field(fields, "save_path"), tuple(files)))
    return finished, hashes


def is_sample_or_trailer(stem: str) -> bool:
    """True for sample/trailer extras — not titles like Trailer Park Boys."""
    from plex_queue.titles import ARTICLES

    parts = [part for part in re.split(r"[.\-_ ]+", stem.lower()) if part]
    if not parts:
        return False
    # Ignore trailing quality tags so "Movie.Trailer.1080p" still counts.
    stripped_year = False
    while parts and (
        parts[-1] in QUERY_TAGS
        or parts[-1] in TAGS
        or parts[-1] in RESOLUTION_NUMBERS
        or re.fullmatch(r"\d+p", parts[-1])
        or is_year(parts[-1])
    ):
        if is_year(parts[-1]):
            stripped_year = True
        parts.pop()
    if not parts or parts[-1] not in {"trailer", "trailers", "sample", "samples"}:
        return False
    # Film titled "Trailer" / "Sample" with a theatrical year is not an extra.
    if len(parts) == 1 and stripped_year:
        return False
    # "The Trailer" / "The Sample" are titles; "Movie Trailer" / bare extras count.
    body = [part for part in parts[:-1] if part not in ARTICLES]
    return bool(body) or len(parts) == 1


def _extra(path: str) -> bool:
    return is_sample_or_trailer(Path(path).stem)


def _field(fields: dict, name: str) -> str:
    if name in fields:
        return _text(fields[name])
    return _text(fields.get(name.encode()))


def _text(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value or "")
