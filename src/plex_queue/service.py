from __future__ import annotations

import logging
import sqlite3
import threading
import urllib.error
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

from plex_queue.boost import (
    MANUAL_STUCK_MIN_AGE_SECONDS,
    MAX_MAGNETS_PER_TITLE,
    STUCK_MIN_AGE_SECONDS,
    clear_boost_siblings,
    group_torrents_by_title,
    is_stuck,
    pick_alternate_hit,
    request_from_label_or_name,
    title_group_key,
    title_group_key_for_torrent,
    title_group_key_from_label,
    title_key_is_precise,
)
from plex_queue.decide import (
    AlreadyHave,
    Enqueue,
    NoUpgrade,
    NothingFound,
    UnknownQuality,
    decide,
    replaceable_copies,
)
from plex_queue.errors import public_error, redact_paths
from plex_queue.imdb import (
    Identity,
    fetch_collection,
    fetch_imdb,
    infer_kind,
    suggest_identities,
)
from plex_queue.identity import (
    AMBIGUOUS,
    MATCH,
    MISMATCH,
    classified_premiere_year,
    copy_confirms_series_year,
    copy_match,
    release_identity,
    replace_path_confirms_series,
    series_identity_ready,
)
from plex_queue.library import fill_heights
from plex_queue.models import Copy, Torrent, bucket, torrent_line
from plex_queue.place import Label, cleaned_title, is_complete, under_roots
from plex_queue.search import dedupe_hits, magnet_uri
from plex_queue.titles import (
    MAX_SHOW_SEASONS,
    Request,
    all_of_me_title,
    film_show_title,
    franchise_match,
    parse_request,
    phrase_match,
    tokenize,
    video_height,
)
from plex_queue.events import duration_ms, emit, timed
from plex_queue.request_log import RequestOutcomeLog
from plex_queue.tidy import (
    apply_action,
    audit,
    format_apply_result,
    format_kind_report,
    format_report,
    upgrade_replace_paths,
)
from plex_queue.tidy_select import filter_confidence, parse_batch_ex, select_rows
from plex_queue.upgrades import (
    RECYCLE_BIN,
    merge_trash_paths,
    candidate_replace_paths,
    confirmed_upgrade_drops,
    move_to_trash,
    path_key,
    retire_replaced_files,
)
import os
import shutil

def _tidy_kind_label(kind: str, confidence: str | None = None) -> str:
    """Owner-facing batch token for a tidy kind (+ optional trash confidence)."""
    if kind == "trash":
        if confidence == "weak":
            return "weak"
        if confidence == "plex":
            return "dupes"
        return "dupes/weak"
    return {
        "move": "moves",
        "rename": "renames",
        "scan": "orphans",
        "leftover": "leftovers",
        "report": "reports",
    }.get(kind, kind or "actions")


RECENT_WINDOWS = {
    "day": (timedelta(hours=24), "24 hours"),
    "24h": (timedelta(hours=24), "24 hours"),
    "today": (timedelta(hours=24), "24 hours"),
    "week": (timedelta(days=7), "7 days"),
    "month": (timedelta(days=30), "30 days"),
}


@dataclass(frozen=True)
class Clarify:
    query: str
    text: str
    # When False, Telegram omits the Movie/TV buttons (avoids looping on a
    # movie cue that IMDB already contradicted).
    with_choose: bool = True


@dataclass(frozen=True)
class FollowUp:
    """Ask for a short follow-up; the next Telegram message continues ``query``."""

    query: str
    text: str
    mode: str  # "season" | "title"


@dataclass(frozen=True)
class TitlePick:
    """Ask the user to pick one of several IMDB title matches (reply 1–N)."""

    query: str
    text: str
    options: tuple[Identity, ...]  # 2..5


@dataclass(frozen=True)
class RequestBudget:
    """Hourly allowance that is spent only when a request adds a torrent.

    ``reserve`` takes one slot atomically right before a torrent is added and
    returns a token for it (None when no slot is left). ``release`` hands that
    exact slot back when the request ends without having added anything.
    Lookups that add nothing never end up spending.
    """

    limit: int
    reserve: Callable[[], object | None]
    release: Callable[[object], None]


@dataclass
class _RequestContext:
    user_id: int | None = None
    budget: RequestBudget | None = None
    name: str = ""
    charged: bool = False  # a budget slot is reserved for this request
    token: object | None = None  # identifies that slot for release
    added: bool = False  # a torrent was really added
    title: str = ""
    kind: str = ""
    season: int | None = None
    episode: int | None = None
    tokens: tuple[str, ...] = ()
    queued: int = 0  # torrents this request actually added


class Service:
    def __init__(
        self,
        library,
        search,
        deluge,
        min_height: int = 1080,
        access=None,
        ledger=None,
        roots: list[Path] | tuple[Path, ...] | None = None,
        trash_dir: Path | None = None,
        tidy_ledger=None,
        plex=None,
        tidy_buckets: dict | None = None,
        import_margin: int = 0,
        plex_db: Path | None = None,
        guest_max_active: int = 0,
        on_guest_add: Callable[[str], None] | None = None,
        outcomes_log: RequestOutcomeLog | None = None,
    ):
        self.library = library
        self.search = search
        self.deluge = deluge
        self._search_ambiguous = False
        self._series_imdb_cache: dict[tuple[tuple[str, ...], int], str | None] = {}
        self.min_height = min_height
        self.access = access
        self.ledger = ledger
        self.roots = tuple(Path(root) for root in (roots or ()))
        self.trash_dir = Path(trash_dir) if trash_dir else None
        self.tidy_ledger = tidy_ledger
        self.plex = plex
        self.tidy_buckets = dict(tidy_buckets or {})
        self.import_margin = int(import_margin or 0)
        self.plex_db = Path(plex_db) if plex_db else getattr(library, "plex_db", None)
        self.guest_max_active = max(0, int(guest_max_active or 0))
        # Owner ping when someone else actually adds a torrent. Failures here
        # must not fail the request.
        self.on_guest_add = on_guest_add
        self.outcomes_log = outcomes_log
        # Hashes added for a guest when the ledger write failed. They still
        # count toward that guest's active cap until the torrent finishes.
        self._orphan_adds: dict[int, set[str]] = {}
        self._lock = threading.RLock()
        # One request runs on one worker thread; collection and season fills
        # call request() recursively, so the context lives per thread.
        self._local = threading.local()

    def _ctx(self) -> _RequestContext | None:
        return getattr(self._local, "ctx", None)

    def _requester(self) -> int | None:
        ctx = self._ctx()
        return ctx.user_id if ctx is not None else None

    def _reserve_budget(self, brief: bool) -> str | None:
        """Reserve this request's hourly slot just before adding a torrent.

        Returns a user message when the allowance is already used up. Once a slot
        is reserved, the rest of the same request adds for free. The slot is
        handed back in ``request`` if nothing ends up being added.
        """
        ctx = self._ctx()
        if ctx is None or ctx.budget is None or ctx.charged:
            return None
        token = ctx.budget.reserve()
        if token is not None:
            ctx.charged = True
            ctx.token = token
            return None
        if brief:
            return "Hourly limit reached"
        return (
            f"You've reached your limit of {ctx.budget.limit} requests that add "
            "downloads this hour. Titles already on Plex don't count. Try again later."
        )

    def _spent(self) -> None:
        """Note that a torrent was really added, so the reserved slot stays spent."""
        ctx = self._ctx()
        if ctx is not None:
            ctx.added = True

    def _orphan_requester(self, info_hash: str) -> int | None:
        """Requester to record when a previous ledger write for this add failed."""
        uid = self._requester()
        if uid is None:
            return None
        digest = info_hash.lower()
        if digest in self._orphan_adds.get(int(uid), set()):
            return int(uid)
        if self.ledger is not None and digest in self.ledger.orphans_for(uid):
            return int(uid)
        return None

    def _guest_add_text(self, parsed, display, replacing, *, episode=None) -> str | None:
        """Owner ping text when someone else just added a torrent. None to skip."""
        if self.on_guest_add is None or self.access is None or not self.access.owner_id:
            return None
        uid = self._requester()
        if uid is None or self.access.is_owner(int(uid)):
            return None
        ctx = self._ctx()
        who = _one_line(redact_paths((ctx.name if ctx else "") or "")) or f"id {uid}"
        title = _one_line(redact_paths(_requested_label(parsed, display, episode)), limit=160)
        height = getattr(replacing, "height", None) if replacing is not None else None
        if height:
            detail = f"Replacing a {int(height)}p copy."
        elif replacing is not None and getattr(replacing, "path", None):
            detail = "Replacing a lower-quality copy."
        else:
            detail = "New — not in the library."
        return f"{who} requested {title}.\n{detail}"

    def _send_guest_adds(self, notes: list[str]) -> None:
        if not notes or self.on_guest_add is None:
            return
        for note in notes:
            try:
                self.on_guest_add(note)
            except Exception as exc:
                log.warning("guest-add notification failed: %s", type(exc).__name__)

    def guest_active_count(
        self, torrents: list | None = None, user_id: int | None = None,
    ) -> int:
        """Count incomplete Deluge torrents (optional pre-fetched list).

        With ``user_id`` (and a ledger) only torrents that person added count, so
        one person's queue never uses up someone else's allowance. Without it,
        every unfinished torrent counts.
        """
        items = torrents if torrents is not None else self.deluge.list_torrents()
        incomplete = [
            torrent for torrent in items
            if not is_complete(torrent.state, torrent.progress)
        ]
        if user_id is None or self.ledger is None:
            return len(incomplete)
        states = self.ledger.states()
        orphans = set(self._orphan_adds.get(int(user_id), set()))
        orphans |= self.ledger.orphans_for(user_id)
        return sum(
            1 for torrent in incomplete
            if torrent.hash.lower() in orphans
            or (states.get(torrent.hash.lower()) or {}).get("requested_by") == user_id
        )

    def guest_queue_blocked(
        self, extra: int = 1, *, active: int | None = None, torrents: list | None = None,
        user_id: int | None = None,
    ) -> str | None:
        """Return a user message when this guest should not start more downloads.

        ``extra`` is how many magnets are about to be added (default one).
        Pass ``active`` to use a local running count (avoids stale re-lists and
        mid-loop false blocks after a batch was pre-checked). The count is the
        requesting guest's own unfinished torrents.
        """
        max_active = self.guest_max_active
        if max_active <= 0:
            return None
        if user_id is None:
            user_id = self._requester()
        if active is None:
            active = self.guest_active_count(torrents, user_id)
        if active + max(1, int(extra)) > max_active:
            return (
                f"You already have {active} unfinished downloads "
                f"(guest limit {max_active}). Try again once some finish, "
                "or ask the owner."
            )
        return None

    def request(
        self, query: str, kind: str | None = None, resolver=None,
        collection_resolver=None, brief: bool = False, as_guest: bool = False,
        kind_lookup=None, user_id: int | None = None,
        budget: RequestBudget | None = None,
        requester_name: str | None = None,
    ) -> str | Clarify | FollowUp:
        """Look up a title and queue it when needed.

        ``user_id`` records who added any torrent (for per-guest active caps).
        ``budget`` is spent once, and only if a torrent is actually added.
        ``requester_name`` is a display name for the owner ping when this person
        is not the owner and a torrent is actually added.
        """
        if self._ctx() is not None:
            # Nested call from a collection or season fill: same request.
            return self._request_body(
                query, kind, resolver, collection_resolver, brief, as_guest, kind_lookup,
            )
        ctx = _RequestContext(
            user_id=user_id,
            budget=budget,
            name=_one_line(redact_paths(requester_name or ""), limit=80),
        )
        self._local.ctx = ctx
        started = timed()
        result = None
        failed = False
        try:
            result = self._request_body(
                query, kind, resolver, collection_resolver, brief, as_guest, kind_lookup,
            )
            return result
        except Exception:
            failed = True
            raise
        finally:
            self._local.ctx = None
            if ctx.charged and not ctx.added and ctx.budget is not None:
                # Reserved a slot but nothing was added (a failed add, say).
                ctx.budget.release(ctx.token)
            self._emit_request_summary(query, result, ctx, started, failed=failed)

    def _request_body(
        self, query: str, kind: str | None, resolver, collection_resolver,
        brief: bool, as_guest: bool, kind_lookup,
    ) -> str | Clarify | FollowUp:
        display = cleaned_title(query)
        parsed = parse_request(query)
        if parsed.imdb_id:
            lookup = resolver or fetch_imdb
            identity = lookup(parsed.imdb_id)
            if identity is None:
                return (
                    f"I couldn't look up {parsed.imdb_id}. "
                    "Paste the IMDB link again, or send the title and I'll ask "
                    "whether it is a movie or a TV show."
                )
            display = identity.title or display
            parsed = _from_identity(query, identity)
        else:
            if kind not in {"movie", "show"} and parsed.kind not in {"movie", "show"}:
                lookup = kind_lookup if kind_lookup is not None else infer_kind
                try:
                    inferred = lookup(query)
                except (OSError, urllib.error.URLError, TimeoutError):
                    log.warning("service.Service._request_body: handled (OSError, urllib.error.URLError, TimeoutError)", exc_info=True)
                    inferred = None
                if inferred in {"movie", "show"}:
                    kind = inferred
            if kind in {"movie", "show"}:
                collection = parsed.collection
                franchise = parsed.franchise
                # Picking "TV show" without a season means fill the whole series —
                # do not ask again for "all" / S01.
                title = " ".join(
                    str(display or " ".join(parsed.tokens)).split()
                )
                if (
                    kind == "show"
                    and parsed.season is None
                    and parsed.episode is None
                    and not collection
                ):
                    collection = True
                    franchise = franchise or title or None
                parsed = Request(
                    parsed.raw, parsed.tokens, parsed.year, parsed.season,
                    parsed.episode, kind, parsed.imdb_id, collection,
                    franchise, parsed.collection_limit,
                )
        # Known films never season-fill, even after kind / pack cues.
        title = " ".join(str(display or " ".join(parsed.tokens)).split())
        me = all_of_me_title(title)
        film = None if me else film_show_title(title)
        if me and parsed.season is None and parsed.episode is None:
            parsed = Request(
                parsed.raw, tuple(tokenize(me)), parsed.year, parsed.season,
                parsed.episode, "movie", parsed.imdb_id, False, None,
                parsed.collection_limit,
            )
        elif film and parsed.season is None and parsed.episode is None:
            parsed = Request(
                parsed.raw, tuple(tokenize(film)), parsed.year,
                parsed.season, parsed.episode, "movie", parsed.imdb_id,
                False, None, parsed.collection_limit,
            )
        # Explicit "Title movie" when IMDB only has a TV show — do not search films.
        if (
            parsed.kind == "movie"
            and not parsed.imdb_id
            and parsed.season is None
            and parsed.episode is None
            and not brief
            and not me
            and not film
        ):
            conflict = _movie_cue_but_imdb_show(title, query=title)
            if conflict is not None:
                return conflict
        self._capture_request(parsed, display or title)
        if parsed.collection and not brief:
            if parsed.kind == "show":
                return self._fill_show_seasons(parsed, as_guest=as_guest)
            if parsed.kind == "movie":
                return self._fill_gaps(
                    parsed, collection_resolver, resolver, as_guest=as_guest,
                )
            return _clarify(query)
        if parsed.kind not in {"movie", "show"}:
            return _clarify(query)
        if len("".join(parsed.tokens)) < 3:
            shown = display or " ".join(parsed.tokens) or query
            if brief:
                return FollowUp(
                    shown.strip() or query.strip(),
                    "Tell me a bit more of the title.",
                    "title",
                )
            return FollowUp(
                shown.strip() or query.strip(),
                "Tell me a bit more of the title — reply with the rest "
                '(for example "ception" after "In", or send "Inception movie").',
                "title",
            )

        with self._lock:
            self._ensure_library()
            copies = list(self.library.find(parsed))
        copies = fill_heights(copies)

        if parsed.kind == "show" and parsed.season is None and parsed.episode is None:
            continue_as = None
            if parsed.imdb_id:
                continue_as = f"https://www.imdb.com/title/{parsed.imdb_id}/"
            return _need_show_season(
                display or " ".join(parsed.tokens),
                copies,
                brief,
                continue_as=continue_as,
            )
        season_coverage = (
            parsed.kind == "show"
            and parsed.season is not None
            and parsed.episode is None
        )
        decision = decide(copies, [], self.min_height, season_coverage=season_coverage)
        if isinstance(decision, AlreadyHave):
            return _already(
                decision,
                brief,
                season=parsed.season if season_coverage else None,
                reveal_paths=not as_guest,
            )

        hits = self._without_blocked_deluge_hits(
            parsed, self._search_hits(parsed, display),
        )

        # Re-read after network I/O so a concurrent import is not missed.
        with self._lock:
            fresh = list(self.library.find(parsed))
        known_heights = {copy.path: copy.height for copy in copies if copy.height}
        copies = fill_heights(
            [
                copy if copy.height or copy.path not in known_heights
                else replace(copy, height=known_heights[copy.path])
                for copy in fresh
            ]
        )
        season_label = parsed.season if season_coverage else None
        episode_hits: list = []
        if season_coverage:
            packs, episode_hits = _split_season_hits(hits, parsed.season)
            good_packs = [
                hit for hit in packs
                if hit.seeders > 0
                and (video_height(hit.name) or 0) >= self.min_height
            ]
            if good_packs:
                hits = good_packs
            elif episode_hits:
                return self._queue_season_episodes(
                    parsed, display, copies, episode_hits, brief, as_guest=as_guest,
                )
        decision = decide(copies, hits, self.min_height, season_coverage=season_coverage)
        if isinstance(decision, AlreadyHave):
            return _already(
                decision, brief, season=season_label, reveal_paths=not as_guest,
            )
        if isinstance(decision, UnknownQuality):
            shown = _season_copy_label(decision.copy, season_label)
            if brief:
                return f"Found a copy of unknown quality — {shown}"
            lines = [
                "I found a copy, but I can't tell whether it is 1080p, so I did not queue another one.",
                shown,
            ]
            if not as_guest:
                lines.append(decision.copy.path)
            return "\n".join(lines)
        if isinstance(decision, NoUpgrade):
            if season_coverage and episode_hits:
                return self._queue_season_episodes(
                    parsed, display, copies, episode_hits, brief, as_guest=as_guest,
                )
            shown = _season_copy_label(decision.copy, season_label)
            if brief:
                return (
                    f"Library copy is {decision.height}p, nothing better found — {shown}"
                )
            return (
                f"The library copy is {decision.height}p, and nothing 1080p or higher is available.\n"
                f"{shown}\nCheck Plex for the copy you have."
            )
        if isinstance(decision, NothingFound):
            if season_coverage and episode_hits:
                return self._queue_season_episodes(
                    parsed, display, copies, episode_hits, brief, as_guest=as_guest,
                )
            if getattr(self, "_search_ambiguous", False):
                return _cannot_confirm(parsed, display, brief)
            if brief:
                return "Nothing found to queue"
            if copies:
                return f"I found {copies[0].label}, but nothing new to queue."
            return _nothing_matched(parsed, display)
        assert isinstance(decision, Enqueue)
        notice: str | None = None
        try:
            with self._lock:
                # Final library check under the Deluge lock window.
                latest = fill_heights(list(self.library.find(parsed)))
                final = decide(latest, [], self.min_height, season_coverage=season_coverage)
                if isinstance(final, AlreadyHave):
                    return _already(
                        final,
                        brief,
                        season=parsed.season if season_coverage else None,
                        reveal_paths=not as_guest,
                    )
                replacing_all = (
                    replaceable_copies(
                        latest, self.min_height, season_coverage=season_coverage,
                    )
                    if decision.replacing is not None
                    else []
                )
                torrents = self.deluge.list_torrents()
                existing = _already_in_deluge(
                    torrents,
                    decision.hit,
                    self.min_height,
                    season=parsed.season,
                    episode=parsed.episode,
                    year=parsed.year,
                    ledger=self.ledger,
                    request_imdb=(
                        self._series_imdb_id(parsed)
                        if getattr(decision.hit, "imdb_id", None) or parsed.imdb_id
                        else None
                    ),
                )
                same_hash = next(
                    (
                        torrent for torrent in torrents
                        if torrent.hash.lower() == decision.hit.info_hash.lower()
                    ),
                    None,
                )
                deluge_state = self._deluge_series_state(parsed, torrents)
                if existing:
                    replacing, replacing_all = self._safe_upgrade_targets(
                        parsed, existing, decision.replacing, replacing_all,
                    )
                    self._remember(
                        existing.hash, parsed, display, replacing,
                        replacing_all=replacing_all,
                        requester=self._orphan_requester(existing.hash),
                    )
                    shown = _pretty_name(existing.name)
                    text = (
                        f"Already in Deluge ({existing.state}, {existing.progress:.0f}%): {shown}"
                    )
                    return text if brief else self._noted(text)
                label_year = None
                if same_hash and self.ledger is not None:
                    label = self.ledger.label(same_hash.hash)
                    if label is not None:
                        label_year = label.year
                if (
                    same_hash
                    and self._torrent_confirms_request(
                        parsed, same_hash, hit=decision.hit, ledger_year=label_year,
                    )
                ):
                    shown = _pretty_name(same_hash.name)
                    text = (
                        f"Already in Deluge ({same_hash.state}, {same_hash.progress:.0f}%): {shown}"
                    )
                    return text if brief else self._noted(text)
                if deluge_state == AMBIGUOUS:
                    return _cannot_confirm(
                        parsed, display, brief,
                        torrents=self._ambiguous_deluge_torrents(parsed, torrents),
                    )
                if same_hash:
                    if brief:
                        return "Nothing found to queue"
                    return _nothing_matched(parsed, display)
                if as_guest:
                    blocked = self.guest_queue_blocked()
                    if blocked:
                        return "Guest download limit reached" if brief else blocked
                over_budget = self._reserve_budget(brief)
                if over_budget:
                    return over_budget
                self.deluge.add_magnet(magnet_uri(decision.hit))
                # Deluge accepted it: the slot stays spent even if the ledger write fails.
                self._spent()
                replacing, replacing_all = self._safe_upgrade_targets(
                    parsed, decision.hit, decision.replacing, replacing_all,
                )
                self._remember(
                    decision.hit.info_hash, parsed, display, replacing,
                    replacing_all=replacing_all,
                    requester=self._requester(),
                    count_as_queued=True,
                )
                notice = self._guest_add_text(parsed, display, decision.replacing)
        finally:
            self._send_guest_adds([notice] if notice else [])

        shown = _pretty_name(decision.hit.name)
        if decision.replacing and decision.replacing.height:
            lead = (
                f"Library copy is {decision.replacing.height}p. "
                f"Queued a higher-quality copy ({decision.hit.seeders} seeders):"
            )
            brief_text = (
                f"Queued (upgrade from {decision.replacing.height}p) — {shown}"
            )
        else:
            lead = f"Not in the library. Queued ({decision.hit.seeders} seeders):"
            brief_text = f"Queued (not on Plex) — {shown}"
        text = f"{lead}\n{decision.hit.info_hash[:6]}  {shown}"
        if brief:
            return brief_text
        return self._noted(text)

    def _search_hits(self, parsed: Request, display: str):
        """Search the torrent index; season fills use a broad title query."""
        titled = display.strip() or " ".join(parsed.tokens)
        specific = _search_text(parsed, titled)
        if parsed.kind == "show" and parsed.year:
            # Year-qualified TV must send title, premiere year, and season to
            # the provider. A bare-title page can omit the requested season.
            hits = list(self.search.search(specific) or [])
            confirmed = self._confirmed_series_hits(parsed, dedupe_hits(hits))
            if self._year_search_needs_fallback(confirmed):
                fallback = list(self.search.search(titled, match_as=specific) or [])
                hits = dedupe_hits(hits + fallback)
                confirmed = self._confirmed_series_hits(parsed, hits)
            return confirmed
        if (
            parsed.kind == "show"
            and parsed.season is not None
            and parsed.episode is None
        ):
            # Unqualified season fills still use the larger bare-title page.
            hits = self.search.search(
                titled,
                match_as=specific,
            )
        else:
            hits = self.search.search(specific)
        return self._confirmed_series_hits(parsed, hits)

    def _year_search_needs_fallback(self, hits: list) -> bool:
        """True when confirmed hits cannot satisfy the configured quality floor."""
        for hit in hits:
            if getattr(hit, "seeders", 0) <= 0:
                continue
            height = video_height(getattr(hit, "name", ""))
            if height is None or height >= self.min_height:
                return False
        return True

    def _ledger_year(self, info_hash: str) -> int | None:
        if self.ledger is None:
            return None
        label = self.ledger.label(info_hash)
        if label is None:
            return None
        return label.year

    def _series_imdb_id(self, parsed: Request) -> str | None:
        """Established series IMDb id for this request, if one can be confirmed."""
        if parsed.imdb_id:
            return parsed.imdb_id
        if parsed.kind != "show" or not parsed.year or not parsed.tokens:
            return None
        key = (parsed.tokens, int(parsed.year))
        if key in self._series_imdb_cache:
            return self._series_imdb_cache[key]
        found = None
        try:
            options = suggest_identities(" ".join(parsed.tokens))
        except (OSError, urllib.error.URLError, TimeoutError):
            options = []
        shows = [
            item for item in options
            if item.kind == "show" and item.year == parsed.year and item.imdb_id
        ]
        if len(shows) == 1:
            found = shows[0].imdb_id
        self._series_imdb_cache[key] = found
        return found

    def _torrent_confirms_request(
        self, parsed: Request, torrent, *, hit=None, ledger_year: int | None = None,
    ) -> bool:
        """True when this Deluge torrent is the requested series."""
        if parsed.kind != "show" or not parsed.year:
            return True
        provider_imdb = getattr(hit, "imdb_id", None) if hit is not None else None
        request_imdb = None
        if provider_imdb or parsed.imdb_id:
            request_imdb = self._series_imdb_id(parsed)
        return release_identity(
            parsed.year, torrent.name,
            ledger_year=ledger_year if ledger_year is not None else self._ledger_year(torrent.hash),
            provider_imdb=provider_imdb,
            request_imdb=request_imdb,
        ) == MATCH

    def _hit_identity(self, parsed: Request, hit) -> str:
        provider_imdb = getattr(hit, "imdb_id", None)
        request_imdb = None
        if provider_imdb or parsed.imdb_id:
            request_imdb = self._series_imdb_id(parsed)
        return release_identity(
            parsed.year, getattr(hit, "name", ""),
            ledger_year=self._ledger_year(getattr(hit, "info_hash", "")),
            provider_imdb=provider_imdb,
            request_imdb=request_imdb,
        )

    def _confirmed_series_hits(self, parsed: Request, hits: list):
        """Keep confirmed series matches. Remember when only ambiguous hits remain."""
        self._search_ambiguous = False
        if parsed.kind != "show" or not parsed.year:
            return hits
        confirmed = []
        ambiguous = False
        for hit in hits:
            identity = self._hit_identity(parsed, hit)
            if identity == MATCH:
                confirmed.append(hit)
            elif identity == AMBIGUOUS:
                ambiguous = True
        self._search_ambiguous = ambiguous and not confirmed
        return confirmed

    def _without_blocked_deluge_hits(self, parsed: Request, hits: list):
        """Drop a hit whose Deluge torrent is a confirmed different series."""
        if not parsed.year or parsed.kind != "show":
            return hits
        torrents = self.deluge.list_torrents()
        by_hash = {torrent.hash.lower(): torrent for torrent in torrents}
        kept = []
        for hit in hits:
            torrent = by_hash.get(hit.info_hash.lower())
            if torrent is None:
                kept.append(hit)
                continue
            identity = release_identity(
                parsed.year, torrent.name,
                ledger_year=self._ledger_year(torrent.hash),
            )
            if identity == MISMATCH:
                continue
            kept.append(hit)
        return kept

    def _deluge_series_state(
        self,
        parsed: Request,
        torrents: list[Torrent],
        *,
        episode: int | None = None,
    ) -> str | None:
        """Confirmed duplicate, ambiguous same-title torrent, or neither."""
        if parsed.kind != "show" or not parsed.year:
            return None
        want_episode = parsed.episode if episode is None else episode
        ambiguous = False
        for torrent in torrents:
            torrent_parsed = parse_request(torrent.name)
            torrent_tokens = tokenize(cleaned_title(torrent.name) or torrent.name)
            if parsed.tokens and not phrase_match(parsed.tokens, torrent_tokens):
                continue
            identity = release_identity(
                parsed.year, torrent.name,
                ledger_year=self._ledger_year(torrent.hash),
            )
            same_release = _same_show_release(
                parsed.season, want_episode,
                torrent_parsed.season, torrent_parsed.episode,
            )
            if identity == MATCH and same_release:
                return MATCH
            # A year-qualified season request must not add a pack while an
            # unclassified same-season torrent is already downloading.
            same_season = (
                parsed.season is not None
                and torrent_parsed.season == parsed.season
            )
            if identity == AMBIGUOUS and (same_release or same_season):
                ambiguous = True
        return AMBIGUOUS if ambiguous else None

    def _ambiguous_deluge_torrents(
        self,
        parsed: Request,
        torrents: list[Torrent],
        *,
        episode: int | None = None,
    ) -> list[Torrent]:
        if parsed.kind != "show" or not parsed.year:
            return []
        want_episode = parsed.episode if episode is None else episode
        found = []
        for torrent in torrents:
            torrent_parsed = parse_request(torrent.name)
            torrent_tokens = tokenize(cleaned_title(torrent.name) or torrent.name)
            if parsed.tokens and not phrase_match(parsed.tokens, torrent_tokens):
                continue
            identity = release_identity(
                parsed.year, torrent.name,
                ledger_year=self._ledger_year(torrent.hash),
            )
            same_release = _same_show_release(
                parsed.season, want_episode,
                torrent_parsed.season, torrent_parsed.episode,
            )
            same_season = (
                parsed.season is not None
                and torrent_parsed.season == parsed.season
            )
            if identity == AMBIGUOUS and (same_release or same_season):
                found.append(torrent)
        return found

    def _copy_confirms_series_year(self, parsed: Request, copy) -> bool:
        """True when this file is known to be the requested series year."""
        if parsed.kind != "show" or not parsed.year or copy is None:
            return True
        path = getattr(copy, "path", None) or ""
        real = None
        if path:
            needle = path.replace("\\", "/").lower()
            with self.library._lock:
                for item in self.library.copies:
                    if item.path and item.path.replace("\\", "/").lower() == needle:
                        real = item
                        break
        checked = real if real is not None else copy
        return copy_confirms_series_year(parsed.year, checked)

    def _safe_upgrade_targets(self, parsed: Request, hit, replacing, replacing_all=None):
        """Do not retire a file unless it is confirmed as the requested series."""
        if parsed.kind == "show" and parsed.year:
            if replacing is not None and not self._copy_confirms_series_year(parsed, replacing):
                replacing = None
            replacing_all = [
                copy for copy in (replacing_all or [])
                if self._copy_confirms_series_year(parsed, copy)
            ]
            if replacing is None:
                replacing_all = []
            return replacing, replacing_all
        return replacing, list(replacing_all or [])

    def _queue_season_episodes(
        self,
        parsed: Request,
        display: str,
        copies: list,
        episode_hits: list,
        brief: bool,
        as_guest: bool = False,
    ) -> str:
        """Queue the best release for each missing episode in a season."""
        owned = {
            copy.episode
            for copy in copies
            if copy.episode
            and copy.height
            and copy.height >= self.min_height
        }
        # Best owned file per episode — used as replace_path when upgrading a
        # weak episode that never got a season pack.
        copy_by_episode: dict[int, object] = {}
        for copy in copies:
            if not copy.episode:
                continue
            current = copy_by_episode.get(copy.episode)
            if current is None or (copy.height or 0) > (current.height or 0):
                copy_by_episode[copy.episode] = copy
        best_by_ep: dict[int, object] = {}
        for hit in episode_hits:
            if hit.seeders <= 0:
                continue
            height = video_height(hit.name)
            if height is not None and height < self.min_height:
                continue
            ep = parse_request(hit.name).episode
            if ep is None or ep in owned:
                continue
            current = best_by_ep.get(ep)
            if current is None or hit.seeders > current.seeders:
                best_by_ep[ep] = hit
        if not best_by_ep:
            if getattr(self, "_search_ambiguous", False):
                return _cannot_confirm(parsed, display, brief)
            if brief:
                return "Nothing found to queue"
            if copies:
                return f"I found {copies[0].label}, but nothing new to queue."
            return _nothing_matched(parsed, display)

        queued: list[tuple[int, object]] = []
        pending: list[tuple[int, object]] = []
        notices: list[str] = []
        try:
            return self._queue_season_episodes_locked(
                parsed, display, copy_by_episode, best_by_ep, brief, as_guest,
                queued, pending, notices,
            )
        finally:
            self._send_guest_adds(notices)

    def _queue_season_episodes_locked(
        self, parsed, display, copy_by_episode, best_by_ep, brief, as_guest,
        queued, pending, notices,
    ) -> str:
        with self._lock:
            torrents = self.deluge.list_torrents()
            planned: list[tuple[int, object, object | None]] = []
            for ep in sorted(best_by_ep):
                hit = best_by_ep[ep]
                replacing = copy_by_episode.get(ep)
                if (
                    replacing is not None
                    and replacing.height
                    and replacing.height >= self.min_height
                ):
                    replacing = None
                existing = _already_in_deluge(
                    torrents, hit, self.min_height, season=parsed.season, episode=ep,
                    year=parsed.year,
                    ledger=self.ledger,
                    request_imdb=(
                        self._series_imdb_id(parsed)
                        if getattr(hit, "imdb_id", None) or parsed.imdb_id
                        else None
                    ),
                )
                same_hash = next(
                    (
                        torrent for torrent in torrents
                        if torrent.hash.lower() == hit.info_hash.lower()
                    ),
                    None,
                )
                if existing:
                    replacing, _unused = self._safe_upgrade_targets(
                        parsed, existing, replacing,
                    )
                    self._remember(
                        existing.hash, parsed, display, replacing, episode=ep,
                        requester=self._orphan_requester(existing.hash),
                    )
                    pending.append((ep, existing))
                    continue
                label_year = None
                if same_hash and self.ledger is not None:
                    label = self.ledger.label(same_hash.hash)
                    if label is not None:
                        label_year = label.year
                if (
                    same_hash
                    and self._torrent_confirms_request(
                        parsed, same_hash, hit=hit, ledger_year=label_year,
                    )
                ):
                    pending.append((ep, same_hash))
                    continue
                if self._deluge_series_state(
                    parsed, torrents, episode=ep,
                ) == AMBIGUOUS:
                    continue
                if same_hash:
                    continue
                planned.append((ep, hit, replacing))
            # Guests: all-or-nothing against a local active count so mid-loop
            # re-lists cannot under-count or claim the limit after a partial add.
            local_active = self.guest_active_count(torrents, self._requester())
            if as_guest and planned:
                blocked = self.guest_queue_blocked(
                    extra=len(planned), active=local_active,
                )
                if blocked:
                    return blocked if not brief else "Guest download limit reached"
            if planned:
                over_budget = self._reserve_budget(brief)
                if over_budget:
                    return over_budget
            stopped = False
            for ep, hit, replacing in planned:
                try:
                    self.deluge.add_magnet(magnet_uri(hit))
                    self._spent()
                    replacing, _unused = self._safe_upgrade_targets(
                        parsed, hit, replacing,
                    )
                    self._remember(
                        hit.info_hash, parsed, display, replacing, episode=ep,
                        requester=self._requester(),
                        count_as_queued=True,
                    )
                except Exception:
                    # Keep episodes already accepted. Do not roll them back.
                    log.warning("season episode add stopped")
                    stopped = True
                    break
                notice = self._guest_add_text(
                    parsed, display, replacing, episode=ep,
                )
                if notice:
                    notices.append(notice)
                torrents.append(
                    Torrent(hit.info_hash, hit.name, "Queued", 0, 0, 0)
                )
                local_active += 1
                queued.append((ep, hit))

        shown = display.strip() or " ".join(parsed.tokens)
        if stopped and not queued and not pending:
            if brief:
                return "Could not queue those episodes"
            return "Could not queue those episodes. Try again in a minute."
        if (
            not queued
            and not pending
            and parsed.kind == "show"
            and parsed.year
            and self._deluge_series_state(parsed, self.deluge.list_torrents())
            == AMBIGUOUS
        ):
            live = self.deluge.list_torrents()
            return _cannot_confirm(
                parsed, display, brief,
                torrents=self._ambiguous_deluge_torrents(parsed, live),
            )
        season = parsed.season or 0
        if not queued and pending:
            codes = ", ".join(f"E{ep:02d}" for ep, _ in pending)
            text = (
                f"Already in Deluge for {shown} S{season:02d}: {codes}"
            )
            return text if brief else self._noted(text)
        codes = ", ".join(f"E{ep:02d}" for ep, _ in queued)
        if brief:
            text = f"Queued {len(queued)} episode(s) — {shown} S{season:02d} {codes}"
            if stopped:
                text += " (stopped early)"
            return text
        lines = [
            f"No season pack found. Queued {len(queued)} episode(s) "
            f"of {shown} S{season:02d}:"
        ]
        for ep, hit in queued:
            lines.append(f"E{ep:02d}  {hit.info_hash[:6]}  {_pretty_name(hit.name)}")
        if pending:
            lines.append(
                "Already in Deluge: "
                + ", ".join(f"E{ep:02d}" for ep, _ in pending)
            )
        if stopped:
            lines.append("Stopped before the rest of the season. Try the missing episodes again.")
        return self._noted("\n".join(lines))

    def _fill_gaps(
        self, parsed: Request, collection_resolver, resolver, as_guest: bool = False,
    ) -> str:
        """Check each movie in the set; queue ones that are missing or below quality."""
        name = parsed.franchise or " ".join(parsed.tokens)
        if len("".join(parsed.tokens)) < 3:
            return "Tell me which movies you mean."
        lookup = collection_resolver or fetch_collection
        try:
            members = list(lookup(name))
        except (TimeoutError, OSError):
            log.warning("service.Service._fill_gaps: handled (TimeoutError, OSError)", exc_info=True)
            return "I couldn't look up that set of movies. Try again in a minute."
        if parsed.collection_limit:
            members = members[:parsed.collection_limit]
        members = _franchise_members(name, members)
        if not members:
            return (
                f'I couldn\'t find the movies in "{name}". '
                "Send a specific title or an IMDB link."
            )
        owned = queued = pending = blocked = 0
        lines = []
        for member in members:
            label = member.title if not member.year else f"{member.title} ({member.year})"
            query = member.title if not member.year else f"{member.title} {member.year}"
            result = self.request(
                query, kind="movie", resolver=resolver, brief=True, as_guest=as_guest,
            )
            text = _reply_text(result)
            if "Already on Plex" in text:
                owned += 1
            elif "Already in Deluge" in text:
                pending += 1
            elif text.startswith("Queued"):
                queued += 1
            else:
                blocked += 1
            lines.append(f"{label}: {text}")
        head = _collection_head(len(members), owned, queued, blocked, pending)
        intro = f'Found {len(members)} movie(s) for "{name}":'
        return intro + "\n" + "\n".join(lines) + "\n\n" + head

    def _fill_show_seasons(self, parsed: Request, as_guest: bool = False) -> str:
        """Check each season of a show; queue missing or below-quality season packs."""
        name = parsed.franchise or " ".join(parsed.tokens)
        shown = " ".join(name.split())
        if len("".join(parsed.tokens)) < 3:
            return "Tell me which TV show you mean."
        probe = Request(
            parsed.raw, parsed.tokens, parsed.year, None, None, "show",
            parsed.imdb_id, False, None, None,
        )
        with self._lock:
            self._ensure_library()
            owned_seasons = {
                copy.season
                for copy in self.library.find(probe)
                if copy.season
            }
        owned = queued = pending = blocked = 0
        lines = []
        misses = 0
        last_hit = max(owned_seasons) if owned_seasons else 0
        stopped_after = None
        stop_note = ""
        for season in range(1, MAX_SHOW_SEASONS + 1):
            if parsed.imdb_id:
                season_query = (
                    f"https://www.imdb.com/title/{parsed.imdb_id}/ "
                    f"S{season:02d}"
                )
            else:
                season_query = f"{shown} S{season:02d}"
                if parsed.year:
                    season_query = f"{shown} {parsed.year} S{season:02d}"
            result = self.request(
                season_query, kind="show", brief=True, as_guest=as_guest,
            )
            text = _reply_text(result)
            label = f"S{season:02d}"
            if _season_absent(text):
                misses += 1
                if season <= last_hit:
                    blocked += 1
                    lines.append(f"{label}: {text}")
                if misses >= 2 and season > last_hit:
                    stopped_after = last_hit
                    break
                continue
            misses = 0
            last_hit = max(last_hit, season)
            if "Already on Plex" in text:
                owned += 1
            elif "Already in Deluge" in text:
                pending += 1
            elif text.startswith("Queued"):
                queued += 1
            else:
                blocked += 1
            lines.append(f"{label}: {text}")
            # Stop probing further seasons once a cap is hit.
            lowered = text.lower()
            if "hourly limit reached" in lowered:
                stop_note = "\nStopped at the hourly request limit."
                break
            if as_guest and "guest download limit" in lowered:
                stop_note = "\nStopped at the guest download limit."
                break
        if not lines:
            return (
                f'I couldn\'t find seasons of "{shown}". '
                "Send a specific season like "
                f'"{shown} S01", or an IMDB link.'
            )
        head = _collection_head(len(lines), owned, queued, blocked, pending)
        intro = f'Found {len(lines)} season(s) for "{shown}":'
        text = intro + "\n" + "\n".join(lines) + "\n\n" + head
        if stopped_after:
            text += (
                f"\nNo releases found after S{stopped_after:02d} "
                "(checked the next seasons in the index)."
            )
        text += stop_note
        return text

    def listing(self, which: str) -> str:
        torrents = [item for item in self.deluge.list_torrents() if bucket(item) == which]
        titles = {"active": "In progress", "queued": "Queued", "done": "Finished"}
        if not torrents:
            return self._noted(f"{titles[which]}: nothing.")
        lines = [torrent_line(item) for item in torrents[:30]]
        extra = len(torrents) - len(lines)
        text = f"{titles[which]} ({len(torrents)}):\n" + "\n".join(lines)
        if extra > 0:
            text += f"\n…and {extra} more"
        return self._noted(text)

    def counts(self) -> str:
        torrents = self.deluge.list_torrents()
        totals = {"active": 0, "queued": 0, "done": 0}
        for item in torrents:
            totals[bucket(item)] += 1
        return self._noted(
            f"In progress: {totals['active']}\n"
            f"Queued: {totals['queued']}\n"
            f"Finished: {totals['done']}"
        )

    def boost_stuck(
        self,
        user_id: int | None = None,
        *,
        only_when_added: bool = False,
        min_age_seconds: int | None = None,
    ) -> str:
        """Add one alternate magnet per stuck title group.

        Same-title magnets are grouped (movie+year or show+season/episode). A
        title only gets another magnet when every incomplete member is stuck,
        and only when fewer than ``MAX_MAGNETS_PER_TITLE`` incomplete magnets
        are already queued (one original plus one alternate). Owner-only when
        ``user_id`` is provided; import-cycle auto-boost omits it.

        Manual /boost (``user_id`` set) uses no age wait — 0% and idle is
        enough. Auto-boost keeps the multi-hour gate unless overridden.
        """
        if (
            user_id is not None
            and self.access is not None
            and not self.access.is_owner(user_id)
        ):
            return "Only the owner can do that."
        if min_age_seconds is None:
            min_age_seconds = (
                STUCK_MIN_AGE_SECONDS
                if only_when_added or user_id is None
                else MANUAL_STUCK_MIN_AGE_SECONDS
            )
        # CLI passes owner user_id; treat that like manual (no age wait).
        if user_id is not None and not only_when_added:
            min_age_seconds = MANUAL_STUCK_MIN_AGE_SECONDS
        with self._lock:
            torrents = self.deluge.list_torrents()
        if self.ledger is None:
            return self._noted("Import ledger is not set up.")
        grouped = group_torrents_by_title(self.ledger, torrents)
        candidates = []
        for key, members in grouped.items():
            if not title_key_is_precise(key):
                continue
            incomplete = [
                item for item in members
                if not is_complete(item.state, item.progress)
            ]
            if not incomplete:
                continue
            if not all(
                is_stuck(item, min_age_seconds=min_age_seconds)
                for item in incomplete
            ):
                continue
            candidates.append((key, incomplete))
        if not candidates:
            if only_when_added:
                return ""
            if min_age_seconds <= 0:
                return self._noted(
                    "No stuck title groups (need incomplete magnets at 0% "
                    "with no download for that title)."
                )
            hours = max(1, int(min_age_seconds) // 3600)
            return self._noted(
                "No stuck title groups (every incomplete magnet for a title "
                f"must be at 0% for {hours}+ hours with no download)."
            )
        known = {item.hash.lower() for item in torrents}
        added: list[str] = []
        skipped: list[str] = []
        for _key, members in sorted(candidates, key=lambda row: row[0]):
            line = self._boost_title_group(
                members, known, min_age_seconds=min_age_seconds,
            )
            if line.startswith("Added"):
                added.append(line)
            else:
                skipped.append(line)
        if only_when_added and not added:
            return ""
        bits = []
        if added:
            bits.append(f"Boosted {len(added)}:")
            bits.extend(added)
        if skipped and not only_when_added:
            bits.append(f"Skipped {len(skipped)}:")
            bits.extend(skipped)
        if not bits:
            return self._noted("Nothing to boost.")
        return self._noted("\n".join(bits))

    def clear_boost_siblings(self, finished_hash: str) -> list[str]:
        """Remove incomplete same-title / boost-group peers after import."""
        if self.ledger is None:
            return []
        with self._lock:
            return clear_boost_siblings(self.ledger, self.deluge, finished_hash)

    def _boost_title_group(
        self,
        members: list[Torrent],
        known_hashes: set[str],
        *,
        min_age_seconds: int = STUCK_MIN_AGE_SECONDS,
    ) -> str:
        primary = min(members, key=lambda item: (item.time_added or 0, item.hash))
        short = primary.short_id
        name = _pretty_name(primary.name)
        if self.ledger is None:
            return f"{short}  {name}: import ledger is not set up"
        label = self.ledger.label(primary.hash)
        for item in members:
            if label is None:
                label = self.ledger.label(item.hash)
        parsed, display = request_from_label_or_name(label, primary.name)
        if any(
            not series_identity_ready(
                parsed.year, item.name,
                ledger_year=(
                    self.ledger.label(item.hash).year
                    if self.ledger.label(item.hash) is not None
                    else None
                ),
            )
            for item in members
            if parsed.kind == "show" and parsed.year
        ):
            return (
                f"{short}  {name}: cannot confirm which series this download belongs to"
            )
        if (
            parsed.kind == "show"
            and not parsed.year
            and classified_premiere_year(primary.name) is None
        ):
            return (
                f"{short}  {name}: cannot confirm which series this download belongs to"
            )
        if not parsed.tokens:
            return f"{short}  {name}: could not parse a title to search"
        try:
            hits = self._without_blocked_deluge_hits(
                parsed, self._search_hits(parsed, display),
            )
        except Exception as exc:
            log.warning("service.Service._boost_title_group: handled Exception", exc_info=True)
            return f"{short}  {name}: search failed ({public_error(exc)})"
        group_key = title_group_key(
            kind=parsed.kind,
            title=display,
            year=parsed.year,
            season=parsed.season,
            episode=parsed.episode,
        )
        # Cap + all-stuck re-check + add must be atomic across /boost and auto-boost.
        with self._lock:
            live_rows = {
                item.hash.lower(): item for item in self.deluge.list_torrents()
            }
            known_hashes |= set(live_rows)
            live_group = []
            for item in live_rows.values():
                if is_complete(item.state, item.progress):
                    continue
                item_key = title_group_key_for_torrent(self.ledger, item)
                if group_key and item_key == group_key:
                    live_group.append(item)
            if not live_group:
                return f"{short}  {name}: no longer in Deluge"
            if not all(
                is_stuck(item, min_age_seconds=min_age_seconds)
                for item in live_group
            ):
                return f"{short}  {name}: a copy for this title is progressing"
            # One original plus one alternate, counting only magnets still in
            # Deluge. A removed alternate does not count, so a vanished rescue
            # can be tried once more. Do not stack another while one is queued.
            if len(live_group) >= MAX_MAGNETS_PER_TITLE:
                return (
                    f"{short}  {name}: already has an alternate for this title"
                )
            alternate = pick_alternate_hit(
                hits, min_height=self.min_height, exclude_hashes=known_hashes,
            )
            if alternate is None:
                return (
                    f"{short}  {name}: no other "
                    f"{self.min_height}p+ release found"
                )
            state = self.ledger.state(primary.hash) or {}
            for item in live_group:
                row = self.ledger.state(item.hash) or {}
                if row.get("replace_path") or row.get("replace_paths"):
                    state = row
                    primary = item
                    break
            replacing = None
            replace_path = state.get("replace_path")
            replace_height = state.get("replace_height")
            prior_replace_paths = candidate_replace_paths(state)
            if replace_path:
                replacing = Copy(
                    "movie" if parsed.kind == "movie" else "episode",
                    display,
                    parsed.year,
                    display if parsed.kind == "show" else None,
                    parsed.season,
                    parsed.episode,
                    replace_height if isinstance(replace_height, int) else None,
                    str(replace_path),
                )
            self.deluge.add_magnet(magnet_uri(alternate))
            replacing, _unused = self._safe_upgrade_targets(
                parsed, alternate, replacing,
            )
            if replacing is None:
                prior_replace_paths = []
            elif parsed.kind == "show" and parsed.year:
                prior_replace_paths = [
                    path for path in prior_replace_paths
                    if self._copy_confirms_series_year(
                        parsed,
                        Copy(
                            "episode", display, None,
                            display, parsed.season, parsed.episode, None, str(path),
                        ),
                    )
                ]
            self._remember(
                alternate.info_hash,
                parsed,
                display,
                replacing,
                replace_paths=prior_replace_paths or None,
                episode=parsed.episode,
                requester=int(state["requested_by"]) if state.get("requested_by") else None,
                requester_name=str(state.get("requester_name") or "") or None,
                requested_at=str(state.get("requested_at") or "") or None,
            )
            peer_hashes = [item.hash for item in live_group]
            peer_hashes.append(alternate.info_hash)
            # Prefer an original (no boost_of) as primary when linking.
            link_primary = primary.hash
            for item in live_group:
                row = self.ledger.state(item.hash) or {}
                if not row.get("boost_of"):
                    link_primary = item.hash
                    break
            others = [digest for digest in peer_hashes if digest.lower() != link_primary.lower()]
            self.ledger.link_boost_members(link_primary, others)
            if group_key:
                for digest in peer_hashes:
                    self.ledger.mark(digest, title_key=group_key)
            known_hashes.add(alternate.info_hash.lower())
        shown = display or name
        return (
            f"Added {alternate.info_hash[:6]} for {shown} "
            f"({len(live_group)} stuck, {alternate.seeders} seeders) — "
            f"{_pretty_name(alternate.name)}"
        )

    def recent(self, window: str = "day", *, reveal_paths: bool = False) -> str:
        """List imports transferred into library folders within the time window.

        Guests see titles only; absolute library paths stay owner-only.
        """
        key = (window or "day").strip().lower()
        chosen = RECENT_WINDOWS.get(key)
        if chosen is None:
            return (
                "Usage: /recent, /recent week, or /recent month "
                "(default is the past 24 hours)."
            )
        span, label = chosen
        if self.ledger is None:
            return "Import history is not set up."
        cutoff = datetime.now(timezone.utc) - span
        rows = []
        for digest, state in self.ledger.states().items():
            if state.get("status") not in {"imported", "copied"}:
                continue
            dest = str(state.get("dest") or "").strip()
            if not dest:
                continue
            when = _import_time(state, dest)
            if when is None or when < cutoff:
                continue
            title = _recent_title(self.ledger.label(digest), digest)
            rows.append((when, digest[:6], title, dest))
        rows.sort(key=lambda row: row[0], reverse=True)
        if not rows:
            return self._noted(f"Nothing transferred in the past {label}.")
        lines = [f"Transferred in the past {label} ({len(rows)}):"]
        for when, short, title, dest in rows[:40]:
            stamp = when.astimezone().strftime("%b %d %I:%M %p")
            if reveal_paths:
                lines.append(f"{stamp}  {short}  {title}\n  → {dest}")
            else:
                lines.append(f"{stamp}  {short}  {title}")
        extra = len(rows) - min(len(rows), 40)
        if extra > 0:
            lines.append(f"…and {extra} more")
        return self._noted("\n".join(lines))

    def remove(self, needle: str, delete_files: bool, user_id: int = 0) -> str:
        if self.access is None or not self.access.is_owner(user_id):
            return "Only the owner can do that."
        return self._noted(self.deluge.remove(needle, delete_files))

    _REVIEW_STATUSES = {
        "pending", "awaiting_import", "awaiting_plex", "needs_video",
    }

    def upgrades(self, user_id: int = 0) -> str:
        if self.access is None or not self.access.is_owner(user_id):
            return "Only the owner can do that."
        if self.ledger is None:
            return "Upgrade review is not set up."
        with self._lock:
            ready = []
            stuck = []
            for digest, state in list(self.ledger.states().items()):
                status = state.get("upgrade_status")
                if status not in self._REVIEW_STATUSES:
                    continue
                candidates = candidate_replace_paths(state)
                live = [path for path in candidates if os.path.lexists(path)]
                if candidates and not live:
                    self.ledger.mark(digest, upgrade_status="gone")
                    continue
                replace_path = live[0] if live else state.get("replace_path")
                label = self.ledger.label(digest)
                title = label.title if label else digest[:6]
                if label and label.year:
                    title = f"{title} ({label.year})"
                old_height = state.get("replace_height") or "?"
                if state.get("new_height"):
                    new_label = f"{state['new_height']}p"
                elif status == "pending":
                    new_label = f"{self.min_height}p"
                else:
                    new_label = "?"
                old_name = Path(str(replace_path or "")).name or "(missing)"
                if len(live) > 1:
                    old_name = f"{old_name} (+{len(live) - 1} more)"
                short = digest[:6]
                line = (
                    f"id {short}\n"
                    f"  {title}\n"
                    f"  old {old_height}p → new {new_label}\n"
                    f"  file: {old_name}"
                )
                if status == "pending":
                    ready.append(line)
                else:
                    stuck.append(f"{line}\n  status: {status}")
            self.ledger.flush()
        if not ready and not stuck:
            return "No upgrades waiting for review."
        parts = []
        if ready:
            parts.append(
                "Ready to retire old lower-quality files.\n"
                "The id is the 6-character code after \"id\".\n"
                "Example: /drop 58e38a   or   /keep 58e38a\n"
                "/drop moves the old file into import.trash_dir "
                "(or the Windows Recycle Bin when none is set) — not a hard delete.\n"
                "/keep leaves the old file and clears it from this list.\n\n"
                + "\n\n".join(ready)
            )
        if stuck:
            parts.append(
                "In flight — lower-quality copies will drop automatically once "
                "Plex confirms the higher-quality copy on the same library item.\n"
                "Use /keep <id> if you want to keep the old copy instead.\n\n"
                + "\n\n".join(stuck)
            )
        return "\n\n".join(parts)

    def drop_upgrade(self, needle: str, user_id: int = 0) -> str:
        if self.access is None or not self.access.is_owner(user_id):
            return "Only the owner can do that."
        if self.ledger is None:
            return "Upgrade review is not set up."
        with self._lock:
            digest, state, error = self._find_upgrade(needle, {"pending", "trashing"})
            if error or digest is None or state is None:
                return error or "Nothing matched that upgrade id."
            if state.get("upgrade_status") == "trashing":
                return "That upgrade is already retiring the old copy right now."
            candidates = candidate_replace_paths(state)
            if not candidates:
                return "That upgrade has no old file path recorded."
            label = self.ledger.label(digest)
            if label is not None and label.kind == "show" and label.year:
                candidates = [
                    path for path in candidates
                    if replace_path_confirms_series(
                        label.year,
                        path,
                        library=self.library,
                        title=label.title,
                        season=label.season,
                        episode=label.episode,
                    )
                ]
                if not candidates:
                    return (
                        "That old library file is not confirmed as "
                        f"{label.title} ({label.year}), so I will not retire it."
                    )
            live = [Path(path) for path in candidates if os.path.lexists(path)]
            if not live:
                self._clear_replace_siblings(digest, candidates, "gone")
                self.ledger.mark(digest, upgrade_status="gone")
                self.ledger.flush()
                return "That old library file is already gone. Cleared it from the list."
            new_paths = list(state.get("new_paths") or [])
            drops = list(live)
            if (
                self.plex_db is not None
                and self.plex_db.exists()
                and new_paths
                and label is not None
                and label.kind == "show"
                and label.season is not None
                and label.episode is None
            ):
                try:
                    check = confirmed_upgrade_drops(
                        self.plex_db,
                        new_paths,
                        self.min_height,
                        replace_path=candidates[0],
                        replace_paths=candidates,
                        replace_height=state.get("replace_height")
                        if isinstance(state.get("replace_height"), int)
                        else None,
                        roots=self.roots,
                        season_pack=True,
                        prev_indexed_count=len(new_paths),
                    )
                except (OSError, sqlite3.Error):
                    log.debug("service.drop_upgrade: plex_db read skipped", exc_info=True)
                else:
                    if check.status == "ready" and check.drops:
                        drops = list(check.drops)
            if label is not None and label.kind == "show" and label.year:
                drops = [
                    path for path in drops
                    if replace_path_confirms_series(
                        label.year,
                        str(path),
                        library=self.library,
                        title=label.title,
                        season=label.season,
                        episode=label.episode,
                    )
                ]
                if not drops:
                    return (
                        "That old library file is not confirmed as "
                        f"{label.title} ({label.year}), so I will not retire it."
                    )
            claimed_row = self.ledger.claim_upgrade_drop(digest, {"pending"})
            if claimed_row is None:
                return "That upgrade was already handled."
            retired = retire_replaced_files(
                drops,
                new_paths,
                self.trash_dir,
                self.roots,
                title=label.title if label else "",
                year=label.year if label else None,
            )
            if retired.trashed:
                self.library.forget_files([src for src, _dest in retired.trashed])
            if retired.refresh_dirs and self.plex is not None:
                try:
                    self.plex.refresh_dirs(list(retired.refresh_dirs))
                except Exception:
                    log.warning("service.Service.drop_upgrade: Plex scan failed", exc_info=True)
            if retired.failed:
                err_text = public_error(OSError(retired.failed[0][1]))
                moved = merge_trash_paths(claimed_row, retired.trashed)
                self.ledger.mark(
                    digest,
                    upgrade_status="pending",
                    upgrade_drop_error=err_text,
                    trash_paths=moved or None,
                )
                if retired.trashed:
                    self._clear_replace_siblings(
                        digest, [str(src) for src, _d in retired.trashed], "gone",
                    )
                self.ledger.flush()
                partial = (
                    f" ({len(retired.trashed)} other old file(s) were already moved.)"
                    if retired.trashed else ""
                )
                return f"Could not move the old file: {err_text}{partial}"
            trash_dests = merge_trash_paths(claimed_row, retired.trashed)
            dest = retired.trashed[0][1] if retired.trashed else RECYCLE_BIN
            self.ledger.mark(
                digest,
                upgrade_status="trashed" if trash_dests else "gone",
                trash_path=trash_dests[0] if trash_dests else "",
                trash_paths=trash_dests or None,
                upgrade_drop_error=None,
            )
            self._clear_replace_siblings(
                digest,
                [str(src) for src, _d in retired.trashed],
                "gone",
            )
            self.ledger.flush()
            all_recycled = all(d == RECYCLE_BIN for _s, d in retired.trashed)
            emit(
                "upgrade.drop",
                status="ok",
                torrent_id=digest[:8],
                user_id=user_id,
                auto=False,
                files=len(retired.trashed),
                recycle=all_recycled,
            )
        count = len(retired.trashed)
        noun = "old copy" if count <= 1 else f"{count} old episode files"
        if dest == RECYCLE_BIN:
            return (
                f"Moved {noun} to the Windows Recycle Bin.\n"
                "Empty the Recycle Bin when you're sure."
            )
        return f"Moved {noun} to trash:\n{dest}\nDelete it yourself when you're sure."

    def keep_upgrade(self, needle: str, user_id: int = 0) -> str:
        if self.access is None or not self.access.is_owner(user_id):
            return "Only the owner can do that."
        if self.ledger is None:
            return "Upgrade review is not set up."
        with self._lock:
            digest, state, error = self._find_upgrade(
                needle, self._REVIEW_STATUSES | {"trashing"},
            )
            if error or digest is None or state is None:
                return error or "Nothing matched that upgrade id."
            if not self.ledger.keep_upgrade_if_open(digest, self._REVIEW_STATUSES):
                return "That upgrade is already retiring the old copy right now."
            old = Path(str(state.get("replace_path") or "")).name or "old copy"
        return f"Kept {old}. Removed from the upgrade list."

    def _find_upgrade(
        self, needle: str, statuses: set[str],
    ) -> tuple[str | None, dict | None, str | None]:
        text = needle.strip().lower()
        if not text:
            return None, None, "Usage needs an upgrade id."
        matches = []
        for digest, state in self.ledger.states().items():
            if state.get("upgrade_status") not in statuses:
                continue
            if digest.startswith(text) or digest[:6] == text:
                matches.append((digest, state))
        if not matches:
            return None, None, "No upgrade review matches that id."
        if len(matches) > 1:
            return None, None, "That id matches more than one upgrade. Use more characters."
        return matches[0][0], matches[0][1], None

    def _clear_replace_siblings(
        self, kept: str, replace_paths: str | list[str], status: str,
    ) -> None:
        raw = [replace_paths] if isinstance(replace_paths, str) else list(replace_paths)
        old_keys = {path_key(path) for path in raw if path}
        if not old_keys:
            return
        for digest, state in self.ledger.states().items():
            if digest == kept:
                continue
            if state.get("upgrade_status") not in {
                "pending", "awaiting_import", "awaiting_plex", "needs_video",
            }:
                continue
            other = candidate_replace_paths(state)
            if other and all(path_key(path) in old_keys for path in other):
                self.ledger.mark(digest, upgrade_status=status)

    def _noted(self, text: str) -> str:
        note = getattr(self.deluge, "boot_note", "")
        if note:
            self.deluge.boot_note = ""
            return f"{note}\n{text}"
        return text

    def scan(self) -> str:
        self.library.refresh()
        return "Library reread.\n" + "\n".join(self.library.notes)

    def refresh_plex(
        self,
        user_id: int = 0,
        progress=None,
        *,
        poll_seconds: int = 20,
        max_wait_seconds: int = 5400,
        min_wait_seconds: int = 600,
        idle_polls: int = 9,
        sleep=None,
    ) -> str:
        """Ask Plex to fully refresh every section, wait with status updates, then reread.

        ``progress`` is an optional ``callable(str)`` for interim Telegram/CLI updates.
        Waits at least ``min_wait_seconds`` (default 10m) and ``idle_polls`` quiet
        polls (default ~3m at 20s) after scan activity so multi-section refreshes
        are not declared done during gaps between libraries.
        """
        if self.access is None or not self.access.is_owner(user_id):
            return "Only the owner can do that."
        if self.plex is None:
            return "Plex scan is not configured."
        import time as _time

        sleeper = sleep or _time.sleep

        def report(message: str) -> None:
            if progress is not None and message:
                progress(message)

        from plex_queue.otel_setup import span

        started = timed()
        with span("plex.refresh_all", user_id=user_id):
            report("Stopping any in-progress scan and starting a full Plex refresh…")
            notes, section_ids = self.plex.refresh_all()
            kickoff = "\n".join(notes) if notes else "Refresh requested."
            report(kickoff)
            if section_ids:
                report(
                    f"Watching Plex scan progress (about every {max(5, int(poll_seconds))}s; "
                    f"won't finish before {max(0, int(min_wait_seconds)) // 60}m)…"
                )
                self._wait_for_plex_scan(
                    report,
                    poll_seconds=poll_seconds,
                    max_wait_seconds=max_wait_seconds,
                    min_wait_seconds=min_wait_seconds,
                    idle_polls=idle_polls,
                    sleep=sleeper,
                )
            report("Rereading local Plex DB and drives…")
            self.library.refresh()
            notes.extend(self.library.notes)
            emit(
                "plex.refresh_all",
                status="ok" if section_ids else "error",
                user_id=user_id,
                sections=len(section_ids),
                duration_ms=duration_ms(started),
            )
            summary = ["Plex refresh request complete; local index reread."]
            summary.extend(self.library.notes)
            if not section_ids and notes:
                return "\n".join(notes)
            return "\n".join(summary)

    def _wait_for_plex_scan(
        self,
        report,
        *,
        poll_seconds: int,
        max_wait_seconds: int,
        min_wait_seconds: int,
        idle_polls: int,
        sleep,
    ) -> None:
        from plex_queue.plexscan import format_scan_activities, is_scan_activity

        interval = max(5, int(poll_seconds))
        limit = max(interval, int(max_wait_seconds))
        quiet_needed = max(3, int(idle_polls))
        floor = max(0, int(min_wait_seconds))
        seen_scan = False
        idle_streak = 0
        waited = 0
        last_fingerprint = ""
        while waited < limit:
            sleep(interval)
            waited += interval
            try:
                activities = self.plex.list_activities()
            except Exception:
                log.warning("service.Service._wait_for_plex_scan: handled Exception", exc_info=True)
                activities = None
            if activities is None:
                # Do not treat API failures as "scan finished".
                report("Could not read Plex activity status; still waiting…")
                continue
            scans = [item for item in activities if is_scan_activity(item)]
            if not scans:
                if seen_scan:
                    # Plex often gaps between sections; require quiet + min runtime.
                    idle_streak += 1
                    if idle_streak >= quiet_needed and waited >= floor:
                        report("Plex library scan looks finished.")
                        return
                    if idle_streak >= quiet_needed:
                        minutes, seconds = divmod(max(0, floor - waited), 60)
                        report(
                            "Scan is quiet; holding until the minimum wait elapses "
                            f"({minutes}m {seconds}s left)…"
                        )
                    else:
                        report(
                            "No active library scan right now; waiting in case another "
                            "section starts…"
                        )
                    continue
                if waited >= max(floor, 60, interval * 2):
                    report(
                        "No scan activity reported yet after the minimum wait; "
                        "continuing with a local reread (check Plex Activity)."
                    )
                    return
                report("Waiting for Plex to start scanning…")
                continue
            seen_scan = True
            idle_streak = 0
            fingerprint = "|".join(
                f"{item.title}:{item.subtitle}:{item.progress}" for item in scans[:6]
            )
            if fingerprint == last_fingerprint and waited % (interval * 2) != 0:
                continue
            last_fingerprint = fingerprint
            minutes, seconds = divmod(waited, 60)
            header = f"Plex scan still running ({minutes}m {seconds}s):"
            body = format_scan_activities(activities)
            report(f"{header}\n{body}" if body else header)
        report(
            f"Still scanning after {limit // 60} minutes; rereading the local index now. "
            "Check Plex Activity for the rest."
        )

    def tidy(self, user_id: int = 0, refresh: bool = True) -> str:
        if self.access is None or not self.access.is_owner(user_id):
            return "Only the owner can do that."
        if self.tidy_ledger is None:
            return "Tidy review is not set up."
        from plex_queue.otel_setup import span

        with self._lock:
            notes: list[str] = []
            if refresh:
                started = timed()
                with span("tidy.audit", user_id=user_id):
                    self.library.refresh()
                    notes.extend(self.library.notes)
                    actions, space = self._audit_actions()
                    self.tidy_ledger.replace_pending(
                        [action.as_row() for action in actions]
                    )
                    notes.extend(space)
                    counts: dict[str, int] = {}
                    for action in actions:
                        if action.status != "pending":
                            continue
                        counts[action.kind] = counts.get(action.kind, 0) + 1
                    emit(
                        "tidy.audit",
                        status="ok",
                        user_id=user_id,
                        pending=sum(counts.values()),
                        counts=counts,
                        duration_ms=duration_ms(started),
                    )
            rows = self.tidy_ledger.list(statuses={"pending", "blocked"})
            return format_report(
                rows,
                notes=notes if refresh else None,
                audited_at=self.tidy_ledger.audited_at(),
            )

    def tidy_list(self, needle: str, user_id: int = 0) -> str:
        """Browse pending actions for one kind from the ledger (no re-audit)."""
        if self.access is None or not self.access.is_owner(user_id):
            return "Only the owner can do that."
        if self.tidy_ledger is None:
            return "Tidy review is not set up."
        text = (needle or "").strip()
        if not text:
            return (
                "Usage: /tidy list moves\n"
                "/tidy list renames 41-80\n"
                "/tidy list dupes\n"
                "/tidy list weak\n"
                "/tidy list orphans\n"
                "Shorthand: /tidy moves   /tidy renames   /tidy dupes   /tidy weak"
            )
        with self._lock:
            kind, selector, confidence = parse_batch_ex(text)
            if kind is None:
                return (
                    "Unknown tidy list kind.\n"
                    "Use: moves | renames | dupes | weak | orphans | leftovers"
                )
            # Match apply indexes: bare trash defaults to plex-linked dupes.
            conf = confidence
            if kind == "trash" and conf is None:
                conf = "plex"
            rows = self.tidy_ledger.pending({kind})
            rows = filter_confidence(rows, conf)
            label = _tidy_kind_label(kind, conf)
            if not rows:
                return format_kind_report(
                    [],
                    kind_label=label,
                    audited_at=self.tidy_ledger.audited_at(),
                )
            total = len(rows)
            if (selector or "").strip():
                chosen, error = select_rows(rows, selector)
                if error:
                    return error
                id_to_index = {
                    str(row.get("id") or ""): index
                    for index, row in enumerate(rows, start=1)
                }
                indexes = [
                    id_to_index.get(str(row.get("id") or ""), offset)
                    for offset, row in enumerate(chosen, start=1)
                ]
                return format_kind_report(
                    chosen,
                    kind_label=label,
                    audited_at=self.tidy_ledger.audited_at(),
                    total=total,
                    selector=selector.strip(),
                    indexes=indexes,
                    limit=max(40, len(chosen)),
                )
            return format_kind_report(
                rows,
                kind_label=label,
                audited_at=self.tidy_ledger.audited_at(),
                total=total,
                limit=40,
            )

    def tidy_apply(self, needle: str, user_id: int = 0) -> str:
        if self.access is None or not self.access.is_owner(user_id):
            return "Only the owner can do that."
        if self.tidy_ledger is None:
            return "Tidy review is not set up."
        text = (needle or "").strip()
        if not text:
            return (
                "Usage: /tidy apply <id>\n"
                "/tidy apply dupes\n"
                "/tidy apply weak 20\n"
                "/tidy orphans\n"
                "/tidy apply renames 50\n"
                "/tidy apply moves 1-20\n"
                "/tidy last\n"
                "Selectors: 50 | 1-100 | 1:50 | 1,5,987 | s01 | s01:05 | all"
            )
        with self._lock:
            kind, selector, confidence = parse_batch_ex(text)
            if kind is not None:
                return self._tidy_apply_many(
                    {kind},
                    user_id,
                    selector=selector,
                    confidence=confidence,
                )
            action_id, row, error = self.tidy_ledger.find(
                text.lower(), {"pending", "blocked"},
            )
            if error or action_id is None or row is None:
                return error or "Nothing matched that tidy id."
            if row.get("status") == "blocked" or row.get("kind") == "report":
                return (
                    f"id {action_id} is report-only.\n"
                    f"{row.get('detail') or 'No automatic fix.'}"
                )
            from plex_queue.otel_setup import span

            started = timed()
            with span(
                "tidy.apply",
                action_id=action_id,
                kind=str(row.get("kind") or ""),
                user_id=user_id,
            ):
                try:
                    message = apply_action(
                        row,
                        roots=self.roots,
                        trash_dir=self.trash_dir,
                        plex=self.plex,
                        library=self.library,
                        free_of=lambda path: int(shutil.disk_usage(path).free),
                        margin=self.import_margin,
                        upgrade_paths=self._upgrade_paths(),
                    )
                except (OSError, sqlite3.Error) as exc:
                    log.warning("service.Service.tidy_apply: handled (OSError, sqlite3.Error)", exc_info=True)
                    self.tidy_ledger.mark(
                        action_id, status="failed", error=public_error(exc),
                    )
                    emit(
                        "tidy.apply",
                        status="failed",
                        action_id=action_id,
                        kind=row.get("kind"),
                        user_id=user_id,
                        error=public_error(exc),
                        duration_ms=duration_ms(started),
                    )
                    return f"Could not apply tidy {action_id}: {public_error(exc)}"
                self.tidy_ledger.mark(action_id, status="done")
                self.tidy_ledger.cancel_related(row.get("source"), except_id=action_id)
                emit(
                    "tidy.apply",
                    status="ok",
                    action_id=action_id,
                    kind=row.get("kind"),
                    user_id=user_id,
                    confidence=row.get("confidence") or "plex",
                    duration_ms=duration_ms(started),
                )
                text = f"Applied {action_id}.\n{message}"
                self.tidy_ledger.remember_last_apply(text)
                return text

    def tidy_last(self, user_id: int = 0) -> str:
        """Re-show the most recent apply summary (owner-only)."""
        if self.access is None or not self.access.is_owner(user_id):
            return "Only the owner can do that."
        if self.tidy_ledger is None:
            return "Tidy review is not set up."
        report = self.tidy_ledger.last_apply_report()
        if not report:
            return "No apply report yet. Run /tidy apply … or /tidy orphans first."
        return report

    def tidy_skip(self, needle: str, user_id: int = 0) -> str:
        if self.access is None or not self.access.is_owner(user_id):
            return "Only the owner can do that."
        if self.tidy_ledger is None:
            return "Tidy review is not set up."
        text = (needle or "").strip()
        if not text:
            return (
                "Usage: /tidy skip <id>\n"
                "/tidy skip renames all\n"
                "/tidy skip moves 1-50\n"
                "/tidy skip weak all"
            )
        with self._lock:
            kind, selector, confidence = parse_batch_ex(text)
            if kind is not None:
                return self._tidy_skip_many(
                    {kind},
                    user_id,
                    selector=selector,
                    confidence=confidence,
                )
            action_id, row, error = self.tidy_ledger.find(
                text.lower(), {"pending", "blocked", "failed"},
            )
            if error or action_id is None or row is None:
                return error or "Nothing matched that tidy id."
            self.tidy_ledger.mark(action_id, status="skipped")
            title = row.get("title") or action_id
            emit(
                "tidy.skip",
                status="ok",
                action_id=action_id,
                kind=row.get("kind"),
                user_id=user_id,
            )
            return f"Skipped {action_id} ({title})."

    def tidy_auto_orphans(self, user_id: int = 0) -> str:
        """Audit then apply pending orphan scans only (for tidy.auto after import).

        Returns an empty string when nothing was applied so idle import ticks
        do not Telegram-ping the owner.
        """
        if self.access is None or not self.access.is_owner(user_id):
            return "Only the owner can do that."
        if self.tidy_ledger is None:
            return "Tidy review is not set up."
        started = timed()
        try:
            self.tidy(user_id=user_id, refresh=True)
            pending = len(self.tidy_ledger.pending({"scan"}))
            if pending == 0:
                emit(
                    "tidy.auto",
                    status="ok",
                    pending_scans=0,
                    applied=0,
                    user_id=user_id,
                    duration_ms=duration_ms(started),
                )
                return ""
            report = self.tidy_apply("orphans", user_id=user_id)
            applied = 0
            failed = 0
            # "Applied N action(s), M failed (of …)."
            if "Applied " in report:
                try:
                    applied = int(report.split("Applied ", 1)[1].split(" ", 1)[0])
                except (IndexError, ValueError):
                    log.debug("service.Service.tidy_auto_orphans: handled (IndexError, ValueError)", exc_info=True)
                    applied = 0
            if " failed" in report:
                try:
                    failed = int(
                        report.split(" action(s), ", 1)[1].split(" failed", 1)[0]
                    )
                except (IndexError, ValueError):
                    log.debug("service.Service.tidy_auto_orphans: handled (IndexError, ValueError)", exc_info=True)
                    failed = 1 if "Failed:" in report else 0
            emit(
                "tidy.auto",
                status="ok" if failed == 0 else "partial",
                pending_scans=pending,
                applied=applied,
                failed=failed,
                user_id=user_id,
                duration_ms=duration_ms(started),
            )
            # Silence true no-ops only; surface failures so Plex-down loops are visible.
            if applied <= 0 and failed <= 0 and "Failed:" not in report:
                return ""
            return report
        except Exception as exc:
            emit(
                "tidy.auto",
                status="failed",
                error=public_error(exc),
                user_id=user_id,
                duration_ms=duration_ms(started),
            )
            log.exception("tidy.auto orphan scan failed")
            return f"tidy.auto failed: {public_error(exc)}"

    def _tidy_apply_many(
        self,
        kinds: set[str],
        user_id: int,
        *,
        selector: str = "",
        confidence: str | None = None,
    ) -> str:
        rows = self.tidy_ledger.pending(kinds)
        # Bulk trash without an explicit filter stays Plex-linked only.
        conf = confidence
        if kinds == {"trash"} and conf is None:
            conf = "plex"
        rows = filter_confidence(rows, conf)
        label = _tidy_kind_label(next(iter(kinds)), conf)
        # Large move/rename/leftover batches require an explicit selector (count/range/all).
        if kinds & {"move", "rename", "leftover"} and not (selector or "").strip():
            return (
                f"Pending {label} actions: {len(rows)}.\n"
                "Pass a selector so this is intentional, e.g.\n"
                f"/tidy apply {label} 50\n"
                f"/tidy apply {label} 1-100\n"
                f"/tidy apply {label} all"
            )
        chosen, error = select_rows(rows, selector)
        if error:
            return error
        if not chosen:
            return f"No pending {label} actions."
        started = timed()
        ok = 0
        failed = 0
        successes: list[str] = []
        failures: list[str] = []
        upgrade_paths = self._upgrade_paths()
        interrupted = False
        try:
            for index, row in enumerate(chosen, start=1):
                action_id = str(row.get("id") or "")
                try:
                    message = apply_action(
                        row,
                        roots=self.roots,
                        trash_dir=self.trash_dir,
                        plex=self.plex,
                        library=self.library,
                        free_of=lambda path: int(shutil.disk_usage(path).free),
                        margin=self.import_margin,
                        upgrade_paths=upgrade_paths,
                    )
                except KeyboardInterrupt:
                    log.debug("service.Service._tidy_apply_many: handled KeyboardInterrupt", exc_info=True)
                    interrupted = True
                    break
                except (OSError, sqlite3.Error) as exc:
                    log.warning("service.Service._tidy_apply_many: handled (OSError, sqlite3.Error)", exc_info=True)
                    self.tidy_ledger.mark(action_id, status="failed", error=public_error(exc))
                    failed += 1
                    failures.append(f"{action_id}: failed — {public_error(exc)}")
                    continue
                self.tidy_ledger.mark(action_id, status="done")
                self.tidy_ledger.cancel_related(row.get("source"), except_id=action_id)
                ok += 1
                successes.append(format_apply_result(action_id, row, message))
                if index % 25 == 0 or index == len(chosen):
                    log.info(
                        "tidy apply progress: %s/%s ok=%s failed=%s",
                        index, len(chosen), ok, failed,
                    )
        finally:
            if self.library is not None and kinds & {"move", "rename", "trash"}:
                # One stale-mark after the batch — not after every file.
                self.library.invalidate()
            if ok + failed >= 25:
                self.tidy_ledger.prune_history()
        emit(
            "tidy.apply_batch",
            status=(
                "interrupted" if interrupted
                else ("ok" if failed == 0 else "partial")
            ),
            kinds=sorted(kinds),
            confidence=conf or "",
            selector=selector or "all",
            requested=len(chosen),
            ok=ok,
            failed=failed,
            user_id=user_id,
            duration_ms=duration_ms(started),
        )
        if interrupted:
            lines = [
                f"Interrupted (Ctrl+C) after {ok} applied, {failed} failed "
                f"(of {len(chosen)} queued). Re-run to continue."
            ]
        else:
            lines = [f"Applied {ok} action(s), {failed} failed (of {len(chosen)})."]
        if successes:
            lines.append("")
            lines.append("Done:")
            lines.extend(successes)
        if failures:
            lines.append("")
            lines.append("Failed:")
            lines.extend(failures)
        lines.append("")
        lines.append("Re-show with /tidy last")
        report = "\n".join(lines)
        self.tidy_ledger.remember_last_apply(report)
        return report

    def _tidy_skip_many(
        self,
        kinds: set[str],
        user_id: int,
        *,
        selector: str = "",
        confidence: str | None = None,
    ) -> str:
        rows = self.tidy_ledger.pending(kinds)
        conf = confidence
        if kinds == {"trash"} and conf is None:
            conf = "plex"
        rows = filter_confidence(rows, conf)
        label = _tidy_kind_label(next(iter(kinds)), conf)
        if kinds & {"move", "rename", "leftover"} and not (selector or "").strip():
            return (
                f"Pending {label} actions: {len(rows)}.\n"
                f"Pass a selector, e.g. /tidy skip {label} all"
            )
        chosen, error = select_rows(rows, selector)
        if error:
            return error
        if not chosen:
            return f"No pending {label} actions to skip."
        for row in chosen:
            self.tidy_ledger.mark(str(row.get("id") or ""), status="skipped")
        emit(
            "tidy.skip_batch",
            status="ok",
            kinds=sorted(kinds),
            confidence=conf or "",
            selector=selector or "all",
            count=len(chosen),
            user_id=user_id,
        )
        return f"Skipped {len(chosen)} {label} action(s)."

    def _upgrade_paths(self) -> set[str]:
        if self.ledger is None:
            return set()
        return upgrade_replace_paths(self.ledger.states())

    def _audit_actions(self):
        prior_moves: list[dict] = []
        if self.tidy_ledger is not None:
            prior_moves = self.tidy_ledger.list(
                statuses={"done"}, kinds={"move", "rename", "trash"},
            )
        return audit(
            list(self.library.copies),
            plex_db=self.plex_db,
            buckets=self.tidy_buckets,
            roots=self.roots,
            upgrade_paths=self._upgrade_paths(),
            free_of=lambda path: int(shutil.disk_usage(path).free),
            margin=self.import_margin,
            prior_moves=prior_moves,
        )

    def _ensure_library(self) -> None:
        self.library.ensure_fresh()

    def _remember(
        self,
        info_hash: str,
        parsed: Request,
        display: str,
        replacing=None,
        *,
        replacing_all=None,
        replace_paths: list[str] | tuple[str, ...] | None = None,
        episode: int | None = None,
        requester: int | None = None,
        requester_name: str | None = None,
        requested_at: str | None = None,
        count_as_queued: bool = False,
    ) -> None:
        """Label a torrent in the ledger.

        Pass ``requester`` only where this call just added the torrent. Already
        queued torrents keep whoever added them.

        Pass ``count_as_queued=True`` only on the post-``add_magnet`` path so
        orphan "Already in Deluge" repairs do not look like a fresh queue.
        """
        if self.ledger is None or parsed.kind not in {"movie", "show"}:
            return
        title = display or " ".join(parsed.tokens)
        replace_path = None
        replace_height = None
        roots = self.roots or tuple(getattr(self.library, "roots", ()) or ())
        if replacing is not None and getattr(replacing, "path", None):
            candidate = Path(replacing.path)
            if (
                roots
                and under_roots(candidate, roots)
                and self._copy_confirms_series_year(parsed, replacing)
            ):
                replace_path = str(candidate)
                replace_height = replacing.height
        extra_paths: list[str] = []
        seen_keys: set[str] = set()
        if replace_path:
            extra_paths.append(replace_path)
            seen_keys.add(path_key(replace_path))
        for copy in replacing_all or ():
            raw = getattr(copy, "path", None)
            if not raw:
                continue
            cand = Path(raw)
            key = path_key(cand)
            if key in seen_keys:
                continue
            if (
                roots
                and under_roots(cand, roots)
                and self._copy_confirms_series_year(parsed, copy)
            ):
                seen_keys.add(key)
                extra_paths.append(str(cand))
        for raw in replace_paths or ():
            if not raw:
                continue
            cand = Path(str(raw))
            key = path_key(cand)
            if key in seen_keys:
                continue
            probe = Copy(
                "movie" if parsed.kind == "movie" else "episode",
                title,
                None,
                title if parsed.kind == "show" else None,
                parsed.season,
                parsed.episode,
                None,
                str(cand),
            )
            if (
                roots
                and under_roots(cand, roots)
                and self._copy_confirms_series_year(parsed, probe)
            ):
                seen_keys.add(key)
                extra_paths.append(str(cand))
        ep = parsed.episode if episode is None else episode
        already_requested = False
        if requester and self.ledger is not None:
            prior_state = self.ledger.state(info_hash) or {}
            prior = prior_state.get("requested_by")
            already_requested = bool(prior_state.get("requested_at"))
            if prior and int(prior) != int(requester):
                requester = None
        ctx = self._ctx()
        if requester and ctx is not None and ctx.name:
            requester_name = ctx.name
        elif requester_name:
            requester_name = _one_line(redact_paths(requester_name), limit=80) or None
        record_queue = bool(
            count_as_queued and requester and not already_requested and ctx is not None
        )
        if record_queue:
            ctx.queued += 1
        try:
            self.ledger.remember(
                info_hash,
                Label(parsed.kind, title, parsed.year, parsed.season, ep),
                replace_path=replace_path,
                replace_paths=extra_paths if len(extra_paths) > 1 else None,
                replace_height=replace_height,
                requested_by=requester,
                requester_name=requester_name,
                requested_at=requested_at,
            )
        except Exception as exc:
            # Deluge already accepted the magnet. Tell the guest it queued,
            # and keep the download on this person's cap.
            log.warning("ledger remember failed after add: %s", type(exc).__name__)
            if requester:
                self._orphan_adds.setdefault(int(requester), set()).add(info_hash.lower())
                try:
                    self.ledger.note_orphan(info_hash, int(requester))
                except Exception:
                    log.warning("could not save orphan add")
            if record_queue:
                self._emit_queued(info_hash, parsed, display, ep, requester, requester_name)
            return
        if record_queue:
            self._emit_queued(info_hash, parsed, display, ep, requester, requester_name)
        if requester:
            self._orphan_adds.get(int(requester), set()).discard(info_hash.lower())
            try:
                self.ledger.clear_orphan(info_hash)
            except Exception:
                log.warning("could not clear orphan add")

    def _capture_request(self, parsed, display: str) -> None:
        ctx = self._ctx()
        if ctx is None or ctx.title:
            return
        shown = _one_line(redact_paths(display or " ".join(parsed.tokens)), limit=120)
        ctx.title = shown
        ctx.kind = str(parsed.kind or "")
        ctx.season = parsed.season
        ctx.episode = parsed.episode
        ctx.tokens = tuple(parsed.tokens or ())

    def _emit_request_summary(self, query, result, ctx, started: float, *, failed: bool) -> None:
        title = ctx.title or _one_line(redact_paths(cleaned_title(query) or query), limit=120)
        # Outcome "queued" follows a real add_magnet (_spent → ctx.added), not
        # orphan ledger repairs that may leave ctx.queued at 0.
        outcome = "error" if failed else request_outcome(result, added=ctx.added)
        raw_query = _one_line(redact_paths(str(query or "")), limit=200)
        emit(
            "request",
            status=outcome,
            outcome=outcome,
            title=title or None,
            query=raw_query or None,
            kind=ctx.kind or None,
            season=ctx.season,
            episode=ctx.episode,
            user_id=ctx.user_id,
            requester=ctx.name or None,
            queued=ctx.queued,
            duration_ms=duration_ms(started),
        )
        if self.outcomes_log is not None:
            try:
                self.outcomes_log.record(
                    outcome=outcome,
                    query=raw_query or title or "",
                    title=title or None,
                    kind=ctx.kind or None,
                    season=ctx.season,
                    episode=ctx.episode,
                    tokens=ctx.tokens,
                    user_id=ctx.user_id,
                    queued=ctx.queued,
                )
            except Exception:
                log.warning("request outcome log failed", exc_info=True)

    def recent_requests(self, *, failures_only: bool = False, limit: int = 30) -> str:
        if self.outcomes_log is None:
            return "Request history is not set up."
        return self.outcomes_log.format_recent(
            limit=limit, failures_only=failures_only,
        )

    def _emit_queued(
        self, info_hash, parsed, display, episode, requester: int, requester_name: str | None,
    ) -> None:
        emit(
            "request.queued",
            status="ok",
            title=_one_line(redact_paths(_requested_label(parsed, display, episode)), limit=160),
            kind=parsed.kind or None,
            season=parsed.season,
            episode=parsed.episode if episode is None else episode,
            torrent_id=str(info_hash)[:8],
            user_id=int(requester),
            requester=requester_name or None,
        )


def request_outcome(result: object, *, added: bool) -> str:
    """Bucket a request reply for the dashboard.

    ``added`` wins: a season fill can mention titles already owned and still
    have queued something.
    """
    if added:
        return "queued"
    if isinstance(result, Clarify):
        return "clarify"
    if isinstance(result, TitlePick):
        return "clarify"
    if isinstance(result, FollowUp):
        return "need_input"
    text = " ".join(str(result or "").split()).casefold()
    if "hourly limit" in text or "download limit" in text or "limit reached" in text:
        return "limited"
    if "already in deluge" in text:
        return "already_downloading"
    if (
        "already on plex" in text
        or "already have" in text
        or "library copy is" in text
        or "check plex" in text
        or "unknown quality" in text
    ):
        return "already_have"
    if (
        text.startswith("nothing")
        or "nothing matched" in text
        or "nothing found" in text
        or "nothing new to queue" in text
    ):
        return "nothing"
    if "whether" in text and "movie or" in text:
        return "clarify"
    if (
        "couldn't look up" in text
        or "could not look up" in text
        or "couldn't find" in text
    ):
        return "lookup_failed"
    return "other"


def _one_line(text: str, limit: int = 80) -> str:
    """Collapse whitespace so a display name cannot break the owner ping."""
    clean = " ".join(str(text or "").split())
    if len(clean) > limit:
        return clean[: limit - 1] + "…"
    return clean


def _requested_label(parsed, display, episode) -> str:
    title = " ".join(str(display or " ".join(parsed.tokens)).split()) or "a title"
    title = title.strip().rstrip(",")
    year = getattr(parsed, "year", None)
    if year and str(year) not in title:
        title = f"{title} ({year})"
    if getattr(parsed, "kind", None) == "show" and getattr(parsed, "season", None):
        title = f"{title} S{int(parsed.season):02d}"
        ep = parsed.episode if episode is None else episode
        if ep:
            title = f"{title}E{int(ep):02d}"
    return title


def _clarify(query: str) -> Clarify:
    shown = " ".join(query.split())
    if len(shown) > 80:
        shown = shown[:77] + "..."
    return Clarify(
        query.strip(),
        f'I couldn\'t tell whether "{shown}" is a movie or a TV show.\n'
        'Or send "Title movie", "Title tv show", "Title S01", or an IMDB link.',
    )


def _movie_cue_but_imdb_show(
    title: str,
    *,
    query: str,
    suggest=None,
) -> Clarify | None:
    """When the user forced movie but IMDB only lists this title as a TV show."""
    from plex_queue.imdb import suggest_identities
    from plex_queue.titles import is_year

    shown = " ".join(str(title or "").split())
    if len("".join(tokenize(shown))) < 3:
        return None
    lookup = suggest or suggest_identities
    try:
        options = lookup(shown)
    except (OSError, urllib.error.URLError, TimeoutError):
        log.warning("service._movie_cue_but_imdb_show: handled (OSError, urllib.error.URLError, TimeoutError)", exc_info=True)
        return None
    want = [token for token in tokenize(shown) if not is_year(token)]
    exact_show: list[Identity] = []
    exact_movie: list[Identity] = []
    for option in options:
        words = [token for token in tokenize(option.title) if not is_year(token)]
        if words != want:
            continue
        if option.kind == "show":
            exact_show.append(option)
        elif option.kind == "movie":
            exact_movie.append(option)
    if not exact_show or exact_movie:
        return None
    hit = exact_show[0]
    year = f" ({hit.year})" if hit.year else ""
    bare = hit.title or shown
    return Clarify(
        (query or bare).strip(),
        f'You asked for a movie, but IMDB lists "{bare}{year}" as a TV show.\n'
        f'Reply "{bare} tv show", "{bare} S01", or a TV IMDB link. '
        f"For a film with the same name, send that movie's IMDB link.",
        with_choose=False,
    )


def _cannot_confirm(
    parsed: Request,
    display: str,
    brief: bool = False,
    torrents: list | None = None,
) -> str:
    shown = display.strip() or " ".join(parsed.tokens)
    year = parsed.year
    lines = [
        f'I cannot confirm a {year} series release for "{shown}". '
        "A matching title is present, but its premiere year is not established.",
        "I did not start another download.",
    ]
    blocked = list(torrents or [])
    if blocked:
        first = blocked[0]
        short = getattr(first, "short_id", "") or str(getattr(first, "hash", ""))[:6]
        name = _pretty_name(getattr(first, "name", "") or "")
        lines.append(f"Blocked by {short}  {name}.")
        lines.append(
            f"If that download is this series, label it with /sort {short} show {year}. "
            f"If it is the wrong series or unwanted, remove it with /rm {short}. "
            "Then ask again."
        )
    else:
        lines.append(
            "Send an IMDB link for the series, or a release name that includes "
            "the premiere year before the season marker."
        )
    if brief:
        if blocked:
            short = getattr(blocked[0], "short_id", "") or ""
            return f"Cannot confirm series ({short})" if short else "Cannot confirm series"
        return "Cannot confirm series"
    return "\n".join(lines)


def _nothing_matched(parsed: Request, display: str) -> str:
    shown = " ".join(str(display or " ".join(parsed.tokens)).split()) or "that title"
    if parsed.kind == "show" and parsed.season is not None:
        label = f'"{shown}" S{int(parsed.season):02d}'
        if parsed.episode is not None:
            label = f"{label}E{int(parsed.episode):02d}"
        return (
            f"Nothing matched for {label}. "
            f'Try an IMDB link, or "{shown} S{int(parsed.season):02d}" '
            f'/ "{shown} tv show S{int(parsed.season):02d}".'
        )
    return (
        f'Nothing matched for "{shown}". '
        "Try an IMDB link, or add movie/tv show to the title."
    )


def _from_identity(raw: str, identity: Identity) -> Request:
    titled = identity.title if identity.year is None else f"{identity.title} {identity.year}"
    parsed = parse_request(titled)
    # Keep season/episode/collection cues from the raw text (IMDB URL + "S01"
    # or "tv show" after a follow-up).
    extras = parse_request(raw)
    collection = bool(
        identity.kind == "show"
        and extras.collection
        and extras.season is None
        and extras.episode is None
    )
    franchise = None
    if collection:
        franchise = extras.franchise or identity.title
    return Request(
        raw.strip(), parsed.tokens, identity.year or parsed.year,
        extras.season, extras.episode, identity.kind, identity.imdb_id,
        collection, franchise, extras.collection_limit if collection else None,
    )


def _reply_text(result: object) -> str:
    if isinstance(result, (Clarify, FollowUp, TitlePick)):
        return str(result.text or "")
    return str(result or "")


def _season_absent(result: str) -> bool:
    text = result.strip().casefold()
    return text.startswith("nothing") or "nothing matched" in text or "nothing found" in text


def _collection_head(
    total: int, owned: int, queued: int, blocked: int, pending: int = 0,
) -> str:
    bits = []
    if owned:
        bits.append(f"{owned} already covered")
    if pending:
        bits.append(f"{pending} already in Deluge")
    if queued:
        bits.append(f"{queued} queued")
    if blocked:
        bits.append(f"{blocked} not filled")
    if not bits:
        return f"You already have all {total}. Check Plex."
    if owned == total and not queued and not pending and not blocked:
        return f"You already have all {total}. Check Plex."
    if blocked and not queued and not pending:
        return (
            f"{owned} already covered, {blocked} not filled "
            "(no suitable release or unknown quality)."
        )
    return ", ".join(bits) + "."


def _import_time(state: dict, dest: str) -> datetime | None:
    raw = state.get("imported_at")
    if raw:
        try:
            parsed = datetime.fromisoformat(str(raw))
        except ValueError:
            log.debug("service._import_time: handled ValueError", exc_info=True)
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
    try:
        mtime = Path(dest).stat().st_mtime
    except OSError:
        log.debug("service._import_time: handled OSError", exc_info=True)
        return None
    return datetime.fromtimestamp(mtime, tz=timezone.utc)


def _recent_title(label: Label | None, digest: str) -> str:
    if label is None:
        return digest[:6]
    bits = [label.title]
    if label.year:
        bits[0] = f"{label.title} ({label.year})"
    if label.kind == "show" and label.season:
        if label.episode:
            bits.append(f"S{label.season:02d}E{label.episode:02d}")
        else:
            bits.append(f"S{label.season:02d}")
    return " ".join(bits)


def _search_text(parsed: Request, display: str = "") -> str:
    words = display.strip() or " ".join(parsed.tokens)
    if parsed.year and str(parsed.year) not in words:
        words = f"{words} {parsed.year}"
    if parsed.season and parsed.episode:
        words = f"{words} S{parsed.season:02d}E{parsed.episode:02d}"
    elif parsed.season:
        words = f"{words} S{parsed.season:02d}"
    return words


def _split_season_hits(hits: list, season: int | None) -> tuple[list, list]:
    """Separate season packs from single-episode releases for one season."""
    packs = []
    episodes = []
    for hit in hits:
        parsed = parse_request(hit.name)
        if season is not None and parsed.season != season:
            continue
        if parsed.episode is None:
            packs.append(hit)
        else:
            episodes.append(hit)
    return packs, episodes


def _need_show_season(
    title: str,
    copies: list,
    brief: bool = False,
    *,
    continue_as: str | None = None,
) -> FollowUp:
    shown = " ".join(str(title).split()) or "that show"
    # Prefer an IMDB URL so a later season reply keeps the chosen identity.
    base = " ".join(str(continue_as or shown).split()) or shown
    if brief:
        return FollowUp(
            base,
            f'Tell me a season of "{shown}" — reply with S01, season 1, or 1.',
            "season",
        )
    if not copies:
        return FollowUp(
            base,
            f'Tell me which season of "{shown}". '
            "Reply with S01, season 1, or 1 — or S01E01 for one episode.",
            "season",
        )
    seasons: dict[int, list] = {}
    for copy in copies:
        if copy.season:
            seasons.setdefault(copy.season, []).append(copy)
    lines = _season_lines(seasons)
    sample = min(seasons)
    return FollowUp(
        base,
        f'Found "{shown}" on Plex with {len(seasons)} season(s):\n'
        + "\n".join(lines)
        + f'\nReply with S{sample:02d}, {sample}, or S{sample:02d}E01 '
        "(or tv show for every season).",
        "season",
    )


def _season_lines(seasons: dict[int, list]) -> list[str]:
    lines = []
    for season in sorted(seasons):
        episodes = sorted({copy.episode for copy in seasons[season] if copy.episode})
        heights = [copy.height for copy in seasons[season] if copy.height]
        best = max(heights) if heights else None
        quality = f"{best}p" if best else "unknown quality"
        if episodes:
            span = f"E{min(episodes):02d}-E{max(episodes):02d}"
            lines.append(f"S{season:02d}: {len(episodes)} episode(s) {span}, best {quality}")
        else:
            lines.append(f"S{season:02d}: on disk, best {quality}")
    return lines


def _season_copy_label(copy, season: int | None) -> str:
    if season is None:
        return copy.label
    show = copy.show or copy.title
    return f"{show} S{season:02d}"


def _already(
    decision: AlreadyHave,
    brief: bool = False,
    season: int | None = None,
    *,
    reveal_paths: bool = True,
) -> str:
    shown = _season_copy_label(decision.copy, season)
    if brief:
        return f"Already on Plex at {decision.height}p — {shown}"
    if season is not None:
        lines = [
            f"Already on Plex: season {season} episodes look complete at {decision.height}p "
            "through the highest episode I found.",
            shown,
        ]
        if reveal_paths:
            lines.append(decision.copy.path)
        lines.append(
            "Check Plex. If the season continues past that, request the next episode."
        )
        return "\n".join(lines)
    extra = ""
    if decision.count > 1:
        extra = f"\n{decision.count} copies on disk. Best is {decision.height}p."
    lines = [
        f"Already on Plex at {decision.height}p.{extra}",
        decision.copy.label,
    ]
    if reveal_paths:
        lines.append(decision.copy.path)
    lines.append("Check Plex.")
    return "\n".join(lines)


def _already_in_deluge(
    torrents: list[Torrent],
    hit,
    min_height: int,
    *,
    season: int | None = None,
    episode: int | None = None,
    year: int | None = None,
    ledger=None,
    request_imdb: str | None = None,
) -> Torrent | None:
    """True when Deluge already has this confirmed series release."""
    hit_parsed = parse_request(hit.name)
    want_season = season if season is not None else hit_parsed.season
    want_episode = episode if episode is not None else hit_parsed.episode
    want_year = year
    hit_tokens = tokenize(cleaned_title(hit.name) or hit.name)
    for torrent in torrents:
        torrent_parsed = parse_request(torrent.name)
        label_year = None
        if ledger is not None:
            label = ledger.label(torrent.hash)
            if label is not None:
                label_year = label.year
        same_hash = torrent.hash.lower() == hit.info_hash.lower()
        if want_year:
            identity = release_identity(
                want_year, torrent.name, ledger_year=label_year,
                provider_imdb=getattr(hit, "imdb_id", None) if same_hash else None,
                request_imdb=request_imdb if same_hash else None,
            )
            if identity != MATCH:
                continue
        if same_hash:
            return torrent
        if not _same_show_release(
            want_season, want_episode, torrent_parsed.season, torrent_parsed.episode,
        ):
            continue
        torrent_tokens = tokenize(cleaned_title(torrent.name) or torrent.name)
        if not phrase_match(hit_tokens, torrent_tokens):
            continue
        height = video_height(torrent.name)
        if height is None or height >= min_height or (video_height(hit.name) or 0) <= (height or 0):
            return torrent
    return None


def _same_show_release(
    want_season: int | None,
    want_episode: int | None,
    have_season: int | None,
    have_episode: int | None,
) -> bool:
    """Season/episode must agree so S02 does not match an S01 torrent by title alone."""
    if want_season is None and have_season is None:
        return True
    if want_season is None or have_season is None:
        return False
    if want_season != have_season:
        return False
    if want_episode is None:
        # Season-pack request: only match another pack, not a single episode.
        return have_episode is None
    if have_episode is None:
        # Episode request against a season pack already in Deluge.
        return True
    return want_episode == have_episode


def _pretty_name(name: str) -> str:
    return cleaned_title(name) or " ".join(str(name).replace(".", " ").split())


def _franchise_members(name: str, members: list[Identity]) -> list[Identity]:
    """Keep titles that belong to the franchise; drop unrelated IMDB noise."""
    words = tokenize(name)
    if not words:
        return list(members)
    needles = [words]
    if len(words) > 1:
        needles.append([words[-1]])
    kept = []
    seen = set()
    for member in members:
        title_words = tokenize(member.title)
        if not any(franchise_match(needle, title_words) or phrase_match(needle, title_words) for needle in needles):
            continue
        key = (member.imdb_id, member.title.casefold(), member.year)
        if key in seen:
            continue
        seen.add(key)
        kept.append(member)
    return kept
