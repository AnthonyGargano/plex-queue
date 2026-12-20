"""Subtitle sidecars and leftover junk around tidy video moves.

A tidy move relocates one video file. Its subtitles must follow (renamed to
the new video stem so Plex still pairs them), and the old folder should go
once only release junk (posters, .nfo, tracker banners) is left in it.
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import re
import shutil
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path

from plex_queue.place import (
    SUBTITLE_EXTENSIONS,
    VIDEO_EXTENSIONS,
    confined,
    safe_name,
    under_roots,
)
from plex_queue.titles import TAGS
from plex_queue.upgrades import path_key

log = logging.getLogger(__name__)

# Anything that could be a feature keeps a folder alive, not just Plex formats.
MEDIA_EXTENSIONS = frozenset(VIDEO_EXTENSIONS) | {
    ".mpg", ".mpeg", ".webm", ".flv", ".vob", ".iso", ".divx", ".ogm",
    ".3gp", ".rmvb", ".rm", ".asf", ".m2v", ".mts",
}
JUNK_EXTENSIONS = frozenset({
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tbn",
    ".nfo", ".txt", ".sfv", ".md5", ".sha1", ".srr", ".par2", ".nzb",
    ".url", ".website", ".htm", ".html", ".jpg1", ".txt1",
})
JUNK_NAMES = frozenset({"thumbs.db", "desktop.ini", ".ds_store"})
MAX_JUNK_BYTES = 25_000_000
MAX_SUBTITLE_BYTES = 10_000_000
# VobSub (.idx/.sub) bitmaps are far larger than text subtitles.
MAX_BITMAP_SUBTITLE_BYTES = 250_000_000
_BITMAP_SUBTITLES = frozenset({".sub", ".idx"})
MAX_JUNK_TOTAL_BYTES = 300_000_000
MAX_ENTRIES = 2000
MAX_DEPTH = 3
_PARENT_LEVELS = 3
_PARENT_MAX_FILES = 10
_PARENT_MAX_BYTES = 10_000_000
_PARENT_JUNK = frozenset({".nfo", ".jpg", ".jpeg", ".png", ".tbn", ".txt", ".url", ".db", ".ini", ""})

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_NO_HARDLINK = frozenset(
    code for code in (
        errno.EPERM, errno.EXDEV, errno.EMLINK,
        getattr(errno, "EOPNOTSUPP", None), getattr(errno, "ENOTSUP", None),
    )
    if code is not None
)

_LANGUAGES = {
    "en": ("english", "eng", "en"),
    "es": ("spanish", "spa", "esp", "es", "espanol", "latino", "castellano"),
    "fr": ("french", "fre", "fra", "fr", "francais"),
    "de": ("german", "ger", "deu", "de", "deutsch"),
    "it": ("italian", "ita", "it", "italiano"),
    "pt": ("portuguese", "por", "pt", "portugues", "brazilian", "pob", "ptbr"),
    "nl": ("dutch", "dut", "nld", "nl", "nederlands"),
    "da": ("danish", "dan", "da", "dansk"),
    "sv": ("swedish", "swe", "sv", "svenska"),
    "no": ("norwegian", "nor", "nob", "no", "norsk"),
    "fi": ("finnish", "fin", "fi", "suomi"),
    "pl": ("polish", "pol", "pl", "polski"),
    "cs": ("czech", "cze", "ces", "cs"),
    "sk": ("slovak", "slo", "slk", "sk"),
    "hu": ("hungarian", "hun", "hu", "magyar"),
    "ro": ("romanian", "rum", "ron", "ro"),
    "bg": ("bulgarian", "bul", "bg"),
    "el": ("greek", "gre", "ell", "el"),
    "tr": ("turkish", "tur", "tr"),
    "ru": ("russian", "rus", "ru"),
    "uk": ("ukrainian", "ukr", "uk"),
    "hr": ("croatian", "hrv", "hr"),
    "sr": ("serbian", "srp", "scc", "sr"),
    "sl": ("slovenian", "slv", "sl"),
    "et": ("estonian", "est", "et"),
    "lv": ("latvian", "lav", "lv"),
    "lt": ("lithuanian", "lit", "lt"),
    "ar": ("arabic", "ara", "ar"),
    "he": ("hebrew", "heb", "he"),
    "fa": ("persian", "farsi", "per", "fas", "fa"),
    "hi": ("hindi", "hin"),
    "th": ("thai", "tha", "th"),
    "vi": ("vietnamese", "vie", "vi"),
    "id": ("indonesian", "ind", "id"),
    "ms": ("malay", "may", "msa", "ms"),
    "zh": ("chinese", "chi", "zho", "zh", "chs", "cht", "mandarin", "cantonese"),
    "ja": ("japanese", "jpn", "ja"),
    "ko": ("korean", "kor", "ko"),
    "tl": ("filipino", "tagalog", "fil", "tgl"),
    "eu": ("basque", "baq", "eus"),
    "gl": ("galician", "glg"),
    "ca": ("catalan", "cat", "català"),
    "ta": ("tamil", "tam"),
    "te": ("telugu", "tel"),
    "kn": ("kannada", "kan"),
    "ml": ("malayalam", "mal"),
    "bn": ("bengali", "ben"),
    "is": ("icelandic", "ice", "isl"),
    "mk": ("macedonian", "mac", "mkd"),
    "sq": ("albanian", "alb", "sqi"),
    "bs": ("bosnian", "bos"),
    "ur": ("urdu", "urd"),
}
# Native-language labels used by YTS/Netflix rips ("Español (España).spa").
_NATIVE_NAMES = {
    "español": "es", "espanol": "es", "français": "fr", "português": "pt",
    "türkçe": "tr", "čeština": "cs", "română": "ro", "slovenčina": "sk",
    "hrvatski": "hr", "bokmål": "no", "indonesia": "id", "malaysia": "ms",
    "italiano": "it", "nederlands": "nl", "polski": "pl", "magyar": "hu",
}
_LANGUAGE_WORDS = {
    word: code for code, words in _LANGUAGES.items() for word in words
} | _NATIVE_NAMES
_LANGUAGE_NAMES = {word: code for word, code in _LANGUAGE_WORDS.items() if len(word) > 3}
_EPISODE_CODE = re.compile(
    r"(?i)(?<![a-z0-9])s(\d{1,2})[ ._-]?e(\d{1,3})(?![0-9])|(?<![0-9])(\d{1,2})x(\d{2,3})(?![0-9])"
)
_GENERIC_SUB_DIR = re.compile(r"(?i)^(?:subs?|subtitles?|subtitle)\b")
# "hi" is both Hindi's ISO code and the hearing-impaired tag; treat it as SDH.
_SDH_WORDS = frozenset({"sdh", "hi", "cc"})
_FORCED_WORDS = frozenset({"forced"})
_TOKEN_SPLIT = re.compile(r"[\s._\-\[\](){},]+")


@dataclass
class Inventory:
    """What sits in a folder tree, classified for leftover cleanup."""

    videos: list[Path] = field(default_factory=list)
    subtitles: list[Path] = field(default_factory=list)
    junk: list[Path] = field(default_factory=list)
    unknown: list[Path] = field(default_factory=list)
    truncated: bool = False
    junk_bytes: int = 0

    @property
    def files(self) -> int:
        return (
            len(self.videos) + len(self.subtitles)
            + len(self.junk) + len(self.unknown)
        )


@dataclass
class CarryResult:
    moved: list[tuple[Path, Path]] = field(default_factory=list)
    duplicates: list[Path] = field(default_factory=list)
    left: list[Path] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def final_path(path: Path) -> Path:
    """Resolve a path, collapsing Windows subst and mapped-drive aliases."""
    target = Path(path)
    missing: list[str] = []
    existing = target
    while not existing.exists() and existing.parent != existing:
        missing.append(existing.name)
        existing = existing.parent
    resolved = _final_existing(existing)
    for name in reversed(missing):
        resolved = resolved / name
    return resolved


def _final_existing(path: Path) -> Path:
    if os.name != "nt" or not path.exists():
        try:
            return path.resolve(strict=False)
        except OSError:
            return path
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.CreateFileW(
        str(path),
        0,
        0x00000001 | 0x00000002 | 0x00000004,
        None,
        3,
        0x02000000,  # BACKUP_SEMANTICS so directories can be opened
        None,
    )
    if handle == wintypes.HANDLE(-1).value:
        try:
            return path.resolve(strict=False)
        except OSError:
            return path
    try:
        size = 32768
        buf = ctypes.create_unicode_buffer(size)
        written = kernel32.GetFinalPathNameByHandleW(handle, buf, size, 0)
        if not written or written >= size:
            return path.resolve(strict=False)
        text = buf.value
        if text.startswith("\\\\?\\UNC\\"):
            text = "\\\\" + text[8:]
        elif text.startswith("\\\\?\\"):
            text = text[4:]
        return Path(text)
    finally:
        kernel32.CloseHandle(handle)


def _resolved_key(path: Path) -> str:
    try:
        return path_key(final_path(Path(path)))
    except OSError:
        log.debug("sidecars._resolved_key: handled OSError", exc_info=True)
        return path_key(path)


def is_root(path: Path, roots) -> bool:
    """Textual or resolved match (mapped drive / subst / 8.3 aliases)."""
    key = path_key(path)
    resolved = _resolved_key(path)
    return any(
        key == path_key(root) or resolved == _resolved_key(Path(root))
        for root in roots
    )


def holds_root(folder: Path, roots) -> bool:
    """True when ``folder`` is a library root or has one anywhere beneath it."""
    base = _resolved_key(folder).rstrip("\\/")
    for root in roots:
        candidate = _resolved_key(Path(root)).rstrip("\\/")
        if candidate == base or candidate.startswith(base + os.sep):
            return True
    return is_root(folder, roots)


def is_link_or_junction(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        log.debug("sidecars.is_link_or_junction: handled OSError", exc_info=True)
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    attrs = getattr(info, "st_file_attributes", 0) or 0
    if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    try:
        return bool(path.is_junction())
    except (AttributeError, OSError):
        log.debug("sidecars.is_link_or_junction: handled junction probe", exc_info=True)
        return False


def inventory(folder: Path, *, stop_at_video: bool = False) -> Inventory:
    """Classify files under ``folder`` without following links.

    Links, junctions, devices and oversized trees count as unknown so the
    folder is never treated as disposable.
    """
    result = Inventory()
    seen = 0
    stack: list[tuple[Path, int]] = [(folder, 0)]
    while stack:
        current, depth = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            log.debug("sidecars.inventory: handled OSError", exc_info=True)
            result.unknown.append(current)
            continue
        for entry in entries:
            seen += 1
            if seen > MAX_ENTRIES:
                result.truncated = True
                return result
            path = Path(entry.path)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                log.debug("sidecars.inventory: handled OSError", exc_info=True)
                result.unknown.append(path)
                continue
            attrs = getattr(info, "st_file_attributes", 0) or 0
            if stat.S_ISLNK(info.st_mode) or attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
                result.unknown.append(path)
                continue
            if stat.S_ISDIR(info.st_mode):
                if depth + 1 > MAX_DEPTH:
                    result.unknown.append(path)
                else:
                    stack.append((path, depth + 1))
                continue
            if not stat.S_ISREG(info.st_mode):
                result.unknown.append(path)
                continue
            suffix = path.suffix.lower()
            name = path.name.lower()
            if suffix in MEDIA_EXTENSIONS:
                result.videos.append(path)
                if stop_at_video:
                    return result
            elif suffix in SUBTITLE_EXTENSIONS and info.st_size <= subtitle_limit(suffix):
                result.subtitles.append(path)
            elif (
                (suffix in JUNK_EXTENSIONS or name in JUNK_NAMES or name.startswith("._"))
                and info.st_size <= MAX_JUNK_BYTES
            ):
                result.junk.append(path)
                result.junk_bytes += int(info.st_size)
            else:
                result.unknown.append(path)
    return result


def stem_subtitles(folder: Path, stem: str) -> list[Path]:
    """Regular subtitle files directly in ``folder`` named after ``stem``."""
    found: list[Path] = []
    try:
        entries = list(os.scandir(folder))
    except OSError:
        log.debug("sidecars.stem_subtitles: handled OSError", exc_info=True)
        return found
    for entry in entries:
        path = Path(entry.path)
        if path.suffix.lower() not in SUBTITLE_EXTENSIONS:
            continue
        if _matched_tail(path, stem) is None:
            continue
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            log.debug("sidecars.stem_subtitles: handled OSError", exc_info=True)
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size <= subtitle_limit(path.suffix.lower()):
            found.append(path)
    return found


def sibling_video_stems(folder: Path, source: Path) -> list[str]:
    """Stems of other media files directly in ``folder`` (root-level moves)."""
    stems: list[str] = []
    try:
        entries = list(os.scandir(folder))
    except OSError:
        log.debug("sidecars.sibling_video_stems: handled OSError", exc_info=True)
        return stems
    source_key = path_key(source)
    for entry in entries:
        path = Path(entry.path)
        if path.suffix.lower() in MEDIA_EXTENSIONS and path_key(path) != source_key:
            stems.append(path.stem)
    return stems


def subtitle_limit(suffix: str) -> int:
    return MAX_BITMAP_SUBTITLE_BYTES if suffix in _BITMAP_SUBTITLES else MAX_SUBTITLE_BYTES


def subtitle_tag(name_stem: str, ignore=()) -> str:
    """Plex-style language tag (``en``, ``pt.sdh``) from a subtitle stem.

    ``ignore`` is the video's title as a leading token run; only that prefix
    is skipped, so "The.Italian.Job.2003" is untagged but
    "The.Italian.Job.2003.Italian" is still Italian.
    """
    tokens = [token for token in _TOKEN_SPLIT.split(name_stem.lower()) if token]
    prefix = list(ignore)
    if prefix and tokens[:len(prefix)] == prefix:
        tokens = tokens[len(prefix):]
    flags = []
    if any(token in _SDH_WORDS for token in tokens):
        flags.append("sdh")
    if any(token in _FORCED_WORDS for token in tokens):
        flags.append("forced")
    language = None
    # Codes ("it", "da", "no", "dan") only count in the trailing tag slot so
    # title words ("It", "The Da Vinci Code", "No Time to Die") are not read
    # as languages; full names ("English", "Brazilian") count anywhere.
    trailing = [
        token for token in tokens
        if token not in _SDH_WORDS and token not in _FORCED_WORDS
    ]
    if trailing and trailing[-1] in _LANGUAGE_WORDS:
        language = _LANGUAGE_WORDS[trailing[-1]]
    else:
        for token in reversed(trailing):
            if token in _LANGUAGE_NAMES:
                language = _LANGUAGE_NAMES[token]
                break
    if language is None:
        return ".".join(flags)
    return ".".join([language, *flags])


def _slug(text: str) -> str:
    cleaned = safe_name(text).replace(".", " ")
    cleaned = re.sub(r"\s+", "_", cleaned).strip("_")
    return cleaned[:40] or "sub"


def _matched_tail(sub: Path, old_stem: str) -> str | None:
    """``.eng.sdh`` when ``sub`` is ``<old_stem>.eng.sdh.srt``; None if unrelated."""
    stem = sub.stem
    if not stem.casefold().startswith(old_stem.casefold()):
        return None
    rest = stem[len(old_stem):]
    if rest and not rest.startswith("."):
        return None
    return rest


def _digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _same_bytes(left: Path, right: Path) -> bool:
    try:
        if left.stat().st_size != right.stat().st_size:
            return False
        return _digest(left) == _digest(right)
    except OSError:
        log.debug("sidecars._same_bytes: handled OSError", exc_info=True)
        return False


def plan_carry(
    old_video: Path,
    new_video: Path,
    subtitles: list[Path],
    *,
    solo: bool,
    other_stems=(),
    check_bytes: bool = True,
) -> tuple[list[tuple[Path, Path]], list[Path], list[Path]]:
    """Decide where each subtitle goes: (moves, duplicates, left behind).

    Subtitles named after the old video keep their language tail; when a
    longer sibling stem also matches ("Cars.2.en.srt" vs Cars / Cars.2) the
    sibling wins. ``Subs/<old stem>/…`` belongs to the old video. In a
    single-video folder, generic extras (``Subs/English.srt``) are renamed
    after the new video with a detected language tag, unless they name a
    different episode or video. ``check_bytes=False`` skips content hashing
    (audit preview; duplicates then count as moves).
    """
    old_dir = old_video.parent
    old_stem = old_video.stem
    dest_dir = new_video.parent
    new_stem = new_video.stem
    longer = [
        stem for stem in other_stems
        if len(stem) > len(old_stem) and stem.casefold().startswith(old_stem.casefold())
    ]
    own_code = _episode_code(old_stem)
    own_tokens = set(_tokens(old_stem))
    own_title, _own_years = _title_part(old_stem)
    moves: list[tuple[Path, Path]] = []
    duplicates: list[Path] = []
    left: list[Path] = []
    planned: dict[str, Path] = {}
    planned_digests: set[str] = set()
    candidates: list[tuple[Path, str, str]] = []
    for sub in subtitles:
        tail = None
        if path_key(sub.parent) == path_key(old_dir):
            tail = _matched_tail(sub, old_stem)
            if tail is not None and any(_matched_tail(sub, stem) is not None for stem in longer):
                left.append(sub)
                continue
        if tail is not None:
            fallback = f".alt{tail}"
        elif _in_own_subfolder(sub, old_dir, old_stem) or (
            solo and _fits_solo(sub, old_dir, own_code, own_tokens, own_title)
        ):
            same_title = own_title and _title_part(sub.stem)[0] == own_title
            # Only a same-title name ("The.Italian.Job.2003") needs its title
            # words ignored; "English.srt" next to The English Patient is English.
            tag = subtitle_tag(sub.stem, ignore=own_title if same_title else ())
            tail = f".{tag}" if tag else ""
            fallback = f".{_slug(sub.stem)}{tail}"
        else:
            left.append(sub)
            continue
        candidates.append((sub, tail, fallback))
    # Language-tagged copies win over identical untagged ones (YTS ships both).
    candidates.sort(
        key=lambda item: (
            not subtitle_tag(item[1]),
            path_key(item[0].parent) != path_key(old_dir),
            len(item[0].stem),
            str(item[0]).casefold(),
        ),
    )
    for sub, tail, fallback in candidates:
        suffix = sub.suffix.lower()
        wanted = dest_dir / f"{new_stem}{tail}{suffix}"
        if path_key(wanted) == path_key(sub):
            continue
        digest = ""
        if check_bytes:
            try:
                digest = _digest(sub)
            except OSError:
                log.debug("sidecars.plan_carry: handled OSError", exc_info=True)
                left.append(sub)
                continue
            if digest in planned_digests:
                duplicates.append(sub)
                continue
        outcome = _claim(wanted, sub, planned, check_bytes)
        if outcome == "taken":
            wanted = dest_dir / f"{new_stem}{fallback}{suffix}"
            outcome = _claim(wanted, sub, planned, check_bytes)
            counter = 2
            while outcome == "taken" and counter < 50:
                wanted = dest_dir / f"{new_stem}{fallback}.{counter}{suffix}"
                outcome = _claim(wanted, sub, planned, check_bytes)
                counter += 1
        if outcome == "duplicate":
            duplicates.append(sub)
        elif outcome == "free":
            planned[path_key(wanted)] = sub
            if digest:
                planned_digests.add(digest)
            moves.append((sub, wanted))
        else:
            left.append(sub)
    return moves, duplicates, left


def matched_subtitles(
    old_videos: list[Path] | tuple[Path, ...],
    subtitles: list[Path] | tuple[Path, ...],
    *,
    solo: bool,
) -> set[str]:
    """Normcased subtitle paths owned by ``old_videos`` in the same folder."""
    owned: set[str] = set()
    stems = [video.stem for video in old_videos]
    for old_video in old_videos:
        old_dir = old_video.parent
        old_stem = old_video.stem
        longer = [
            stem for stem in stems
            if len(stem) > len(old_stem) and stem.casefold().startswith(old_stem.casefold())
        ]
        own_code = _episode_code(old_stem)
        own_tokens = set(_tokens(old_stem))
        own_title, _own_years = _title_part(old_stem)
        for sub in subtitles:
            if path_key(sub.parent) == path_key(old_dir):
                tail = _matched_tail(sub, old_stem)
                if tail is not None:
                    if not any(_matched_tail(sub, stem) is not None for stem in longer):
                        owned.add(path_key(sub))
                    continue
            if _in_own_subfolder(sub, old_dir, old_stem) or (
                solo and _fits_solo(sub, old_dir, own_code, own_tokens, own_title)
            ):
                owned.add(path_key(sub))
    return owned


def _episode_code(text: str) -> tuple[int, int] | None:
    matched = _EPISODE_CODE.search(text or "")
    if not matched:
        return None
    season = matched.group(1) or matched.group(3)
    episode = matched.group(2) or matched.group(4)
    return int(season), int(episode)


def _words(text: str) -> list[str]:
    return [
        token for token in _TOKEN_SPLIT.split((text or "").lower())
        if token
        and not token.isdigit()
        and token not in _LANGUAGE_WORDS
        and token not in _SDH_WORDS
        and token not in _FORCED_WORDS
        and token not in TAGS
    ]


_YEAR_TOKEN = re.compile(r"^(?:19|20)\d{2}$")
_YTS_INDEX = re.compile(r"^\d{1,2}_")
_CODE_TOKEN = re.compile(r"^(?:s\d{1,2}e\d{1,3}|\d{1,2}x\d{2,3}|\d{3,4}p)$")


def _title_part(stem: str) -> tuple[list[str], set[str]]:
    """Tokens before the first year / episode code / release tag, plus all years.

    "Movie.2019.iTA.ENG.1080p" → (["movie"], {"2019"}) so release language
    tags stay usable while title words ("The Italian Job") are ignored.
    """
    tokens = [token for token in _TOKEN_SPLIT.split((stem or "").lower()) if token]
    title: list[str] = []
    stopped = False
    for token in tokens:
        if not stopped and (
            _YEAR_TOKEN.match(token) or _CODE_TOKEN.match(token) or token in TAGS
        ):
            stopped = True
        if not stopped:
            title.append(token)
    years = {token for token in tokens if _YEAR_TOKEN.match(token)}
    return title, years


def _relative_dirs(sub: Path, old_dir: Path) -> list[str] | None:
    try:
        return list(sub.parent.relative_to(old_dir).parts)
    except ValueError:
        log.debug("sidecars._relative_dirs: handled ValueError", exc_info=True)
        return None


def _in_own_subfolder(sub: Path, old_dir: Path, old_stem: str) -> bool:
    """``Subs/<old stem>/2_English.srt`` (RARBG/EZTV per-episode folders)."""
    parts = _relative_dirs(sub, old_dir)
    if not parts:
        return False
    return parts[-1].casefold() == old_stem.casefold() and all(
        _GENERIC_SUB_DIR.match(part) for part in parts[:-1]
    )


def _tokens(stem: str) -> list[str]:
    return [token for token in _TOKEN_SPLIT.split((stem or "").lower()) if token]


def _fits_solo(
    sub: Path,
    old_dir: Path,
    own_code,
    own_tokens: set[str],
    own_title: list[str],
) -> bool:
    """Generic subtitle that belongs to the folder's only video.

    Any number the video name lacks (episode "02", sequel "2", year "1999")
    means another video's subtitle; a YTS index ("2_English") does not.
    The name must then be a bare language label, end in a language tag
    ("Latin American.spa"), or start with the video's own title.
    """
    parts = _relative_dirs(sub, old_dir)
    if parts is None or any(not _GENERIC_SUB_DIR.match(part) for part in parts):
        return False
    code = _episode_code(sub.stem)
    if code is not None and code != own_code:
        return False
    tokens = _tokens(sub.stem)
    if tokens and tokens[0].isdigit() and _YTS_INDEX.match(sub.stem):
        tokens = tokens[1:]
    if any(token.isdigit() and token not in own_tokens for token in tokens):
        return False
    if not _words(sub.stem):
        return True
    trailing = [
        token for token in tokens
        if token not in _SDH_WORDS and token not in _FORCED_WORDS
    ]
    if trailing and trailing[-1] in _LANGUAGE_WORDS:
        return True
    return bool(own_title) and _title_part(sub.stem)[0] == own_title


def _claim(wanted: Path, sub: Path, planned: dict[str, Path], check_bytes: bool = True) -> str:
    key = path_key(wanted)
    if key in planned:
        return "duplicate" if check_bytes and _same_bytes(sub, planned[key]) else "taken"
    if os.path.lexists(wanted):
        return "duplicate" if check_bytes and _same_bytes(sub, wanted) else "taken"
    return "free"


def carry_subtitles(
    old_video: Path,
    new_video: Path,
    subtitles: list[Path],
    roots,
    *,
    solo: bool,
    other_stems=(),
) -> CarryResult:
    """Move subtitles next to ``new_video``; never overwrite, never follow links."""
    result = CarryResult()
    moves, result.duplicates, result.left = plan_carry(
        old_video, new_video, subtitles, solo=solo, other_stems=other_stems,
    )
    dest_dir = new_video.parent
    for source, dest in moves:
        try:
            _assert_regular_under_roots(source, roots)
            if path_key(dest.parent) != path_key(dest_dir) or not under_roots(dest, roots):
                raise OSError("Refusing to place a subtitle outside the video folder.")
            if is_link_or_junction(dest_dir):
                raise OSError("Refusing to write into a linked folder.")
            move_exclusive(source, dest)
        except OSError as exc:
            log.warning("could not carry subtitle %s", source, exc_info=True)
            result.failed.append(f"{source.name}: {exc}")
            result.left.append(source)
            continue
        result.moved.append((source, dest))
    return result


def move_exclusive(source: Path, dest: Path) -> None:
    """Move one file without ever replacing an existing destination."""
    try:
        same_volume = os.stat(source.parent).st_dev == os.stat(dest.parent).st_dev
    except OSError:
        log.debug("sidecars.move_exclusive: handled OSError", exc_info=True)
        same_volume = False
    if same_volume:
        if sys.platform == "win32":
            # Windows rename refuses an existing destination.
            os.rename(source, dest)
            return
        try:
            os.link(source, dest)
        except OSError as exc:
            # exFAT/FAT/SMB mounts lack hard links: copy exclusively instead.
            if exc.errno not in _NO_HARDLINK:
                raise
            log.debug("sidecars.move_exclusive: no hard links here; copying", exc_info=True)
        else:
            os.unlink(source)
            return
    created = False
    try:
        with source.open("rb") as reader:
            with dest.open("xb") as writer:
                created = True
                shutil.copyfileobj(reader, writer)
        shutil.copystat(source, dest)
    except BaseException:
        # Only ever remove a partial copy this call created.
        if created:
            try:
                dest.unlink()
            except OSError:
                log.warning("sidecars.move_exclusive: partial copy left at %s", dest, exc_info=True)
        raise
    source.unlink()


def _assert_regular_under_roots(path: Path, roots) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise OSError("Subtitle is missing.") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise OSError("Refusing to move a non-regular subtitle.")
    if not under_roots(path, roots):
        raise OSError("Refusing to move a file outside the library roots.")


def disposable(
    folder: Path,
    roots,
    *,
    accounted: set[str] | None = None,
    parent: bool = False,
) -> tuple[bool, Inventory | None, str]:
    """True when ``folder`` holds only junk (and already-placed duplicate subs).

    ``parent=True`` is the stricter walk-up check: only a handful of small
    artwork/.nfo files (tvshow.nfo, poster.jpg) may go without review.
    """
    accounted = accounted or set()
    if holds_root(folder, roots):
        return False, None, "library root"
    if not under_roots(folder, roots):
        return False, None, "outside library roots"
    if is_link_or_junction(folder):
        return False, None, "linked folder"
    if not folder.is_dir():
        return False, None, "not a folder"
    inv = inventory(folder, stop_at_video=True)
    if inv.truncated:
        return False, inv, "too many files"
    if inv.videos:
        return False, inv, "still has video"
    if inv.unknown:
        return False, inv, "has unrecognised files"
    stray = [sub for sub in inv.subtitles if path_key(sub) not in accounted]
    if stray:
        return False, inv, "has subtitles not matched to a video"
    if parent and (
        len(inv.junk) > _PARENT_MAX_FILES
        or inv.junk_bytes > _PARENT_MAX_BYTES
        or any(path.suffix.lower() not in _PARENT_JUNK for path in inv.junk)
    ):
        return False, inv, "parent has more than artwork"
    if inv.junk_bytes > MAX_JUNK_TOTAL_BYTES:
        return False, inv, "too much data to treat as junk"
    return True, inv, ""


def remove_folder(folder: Path, roots, trash_dir: Path | None, *, recycle: bool | None) -> str:
    """Recycle (or move to trash_dir) a junk-only folder tree."""
    if holds_root(folder, roots) or not under_roots(folder, roots) or is_link_or_junction(folder):
        raise OSError("Refusing to remove that folder.")
    # Prefer trash_dir (a plain move) over the Recycle Bin: send2trash runs with
    # confirmations off, so an item the bin cannot hold may be deleted permanently.
    use_recycle = (
        sys.platform == "win32" and trash_dir is None if recycle is None else recycle
    )
    if use_recycle:
        try:
            from send2trash import send2trash
        except ImportError as exc:
            raise OSError("Send2Trash is not installed; cannot use the Recycle Bin.") from exc
        send2trash(os.fspath(folder))
        if os.path.lexists(folder):
            raise OSError("Recycle Bin move did not remove the folder.")
        return "Recycle Bin"
    if trash_dir is None:
        raise OSError("Set import.trash_dir before removing leftover folders on this system.")
    trash_dir.mkdir(parents=True, exist_ok=True)
    dest = trash_dir / safe_name(folder.name)
    counter = 2
    while os.path.lexists(dest):
        dest = trash_dir / f"{safe_name(folder.name)} ({counter})"
        counter += 1
    shutil.move(os.fspath(folder), os.fspath(dest))
    if not confined(dest, trash_dir):
        raise OSError("Trash move escaped the trash folder.")
    return str(trash_dir)


def settle_folder(
    folder: Path,
    roots,
    trash_dir: Path | None,
    *,
    recycle: bool | None,
    accounted: set[str] | None = None,
) -> list[str]:
    """Remove ``folder`` and junk-only parents once no video or stray subs remain.

    Returns owner-facing notes (what was removed or why it stayed).
    """
    notes: list[str] = []
    current = folder
    for level in range(_PARENT_LEVELS + 1):
        if not os.path.lexists(current):
            break
        ok, inv, reason = disposable(
            current, roots,
            accounted=accounted if level == 0 else None,
            parent=level > 0,
        )
        if not ok:
            if level == 0 and inv is not None and inv.files:
                notes.append(f"Old folder kept ({reason}): {current}")
            break
        parent = current.parent
        try:
            if inv is not None and inv.files == 0 and not any(current.iterdir()):
                current.rmdir()
                where = "removed empty folder"
            else:
                bin_name = remove_folder(current, roots, trash_dir, recycle=recycle)
                junk = len(inv.junk) + len(inv.subtitles) if inv else 0
                where = f"sent old folder ({junk} leftover file(s)) to {bin_name}"
        except OSError as exc:
            log.warning("could not remove leftover folder %s", current, exc_info=True)
            notes.append(f"Old folder kept ({exc}): {current}")
            break
        notes.append(f"Cleaned up: {where}: {current}")
        current = parent
    return notes
