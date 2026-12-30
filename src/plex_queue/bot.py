from __future__ import annotations

import hashlib
import hmac
import logging
import re
import threading
import time
import urllib.error
from collections import defaultdict

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from plex_queue.access import Access
from plex_queue.config import Config
from plex_queue.deluge_remote import DelugeError
from plex_queue.errors import public_error, redact_paths
from plex_queue.events import emit
from plex_queue.imdb import format_title_picks, suggest_identities
from plex_queue.service import Clarify, FollowUp, RequestBudget, Service, TitlePick
from plex_queue.titles import (
    all_of_me_title,
    combine_follow_up,
    film_show_title,
    kind_word,
    parse_request,
)
from plex_queue.host import DownloadHost
from plex_queue.vm import GuestAddress

log = logging.getLogger(__name__)

HELP = """\
How to ask
• Title alone: Inception — if several matches, reply 1-5 to pick one
• Movie: Inception movie
• Whole show (fill missing seasons): The Office tv show
• One season: The Office S01   or   The Office season 1
• One episode: The Office S01E03
• Surest: paste an IMDB link, such as https://www.imdb.com/title/tt0133093/

/active  downloads in progress
/queue   waiting, paused, and checking
/done    finished
/recent  transferred into library folders (past 24 hours)
/recent week  or /recent month
/status  counts
/add <title>  same as sending the title

A copy at 1080p or higher gets a reply to check Plex. Widescreen files count as 1080p when the picture is 1920 wide, even if the frame is shorter.
"All of the Clerks movies" or a trilogy lists every movie found, keeps ones already at 1080p, and queues missing or lower-quality ones.
"All of the Office tv show" or "all seasons of The Office" checks each season, keeps complete 1080p seasons, and queues the rest.
A lower copy queues a higher-quality one when a release exists.
A title you don't have is queued.

Finished downloads land on the shelf that title already uses (kids, documentary, standup, and the others) when that is clear, otherwise on the movie or show drive with enough free space. The VM copy is removed and Plex is scanned.
Once Plex confirms a higher-quality upgrade on the same library item, the old lower-quality copy is moved into import.trash_dir automatically (not hard-deleted).
"""

CHOOSE = InlineKeyboardMarkup(
    [[
        InlineKeyboardButton("Movie", callback_data="kind:movie"),
        InlineKeyboardButton("TV show", callback_data="kind:show"),
    ]]
)

OWNER_HELP = """\
/rm <id>  remove from Deluge and keep the files
/rmdata <id>  remove from Deluge and delete the files
/scan  reread local Plex DB and the drives (no PMS full scan)
/refresh  stop in-progress PMS scans, fully rescan every section (progress), then reread
/upgrades  in-flight or stuck quality upgrades (confirmed ones drop automatically)
/drop <id>  retire a pending old copy manually
/keep <id>  leave the old copy and clear it from the list
/tidy  audit library (duplicates, orphans, misplaced, release-junk renames)
/tidy list moves|renames|dupes|weak|orphans  browse ledger (same indexes as apply)
/tidy moves   /tidy renames   /tidy dupes   /tidy weak  (list shorthand)
/tidy apply <id>  run one proposed fix
/tidy apply dupes  trash strong (Plex-linked) duplicates
/tidy apply weak 20  trash weak title-only duplicates
/tidy apply renames 50   /tidy apply moves 1-20
/tidy apply renames all  /tidy skip renames all
/tidy orphans  ask Plex to scan orphan folders
/tidy last  re-show the last apply report
/tidy skip <id>  dismiss a proposal
Renames only strip movie release-junk folders; sample before renames all.
/import  run one import cycle now (copy finished downloads, scan Plex)
/subs  English OpenSubtitles sidecar status
/subs once  download one batch of missing English .en.srt files
/boost  add one alternate magnet for a title stuck at 0% with no download
/requests  recent request outcomes
/requests fail  recent nothing/clarify/lookup failures
When someone else queues a title, you get a message here: new, or replacing a lower-quality copy.
/allow <id>  let someone request titles
/deny <id>
/users  who is allowed
/sort <id> movie
/sort <id> show
/sort <id> show 2005
"""


class Limiter:
    def __init__(self) -> None:
        # Keep reservation identity independent of the clock (multiple requests
        # can arrive in the same tick). Each entry holds its whole cost.
        self._hits: dict[int, list[tuple[object, float, int]]] = defaultdict(list)
        # Request budgets are checked from worker threads as well as the event loop.
        self._lock = threading.Lock()

    def allow(self, user_id: int, limit: int, window: int = 3600, cost: int = 1) -> bool:
        return self.reserve(user_id, limit, window, cost) is not None

    def reserve(
        self, user_id: int, limit: int, window: int = 3600, cost: int = 1,
    ) -> object | None:
        """Record hit(s) if they fit. Returns a token for ``refund``, or None if full."""
        with self._lock:
            now = time.monotonic()
            recent = [hit for hit in self._hits[user_id] if now - hit[1] < window]
            need = max(1, int(cost))
            if sum(hit[2] for hit in recent) + need > limit:
                self._hits[user_id] = recent
                return None
            token = object()
            recent.append((token, now, need))
            self._hits[user_id] = recent
            return token

    def refund(self, user_id: int, token: object) -> None:
        """Give back only the reservation identified by this token, once.

        A reservation that already aged out of the window is simply gone.
        Other in-flight reservations for the same user are never touched.
        """
        with self._lock:
            hits = self._hits.get(user_id)
            if hits:
                self._hits[user_id] = [hit for hit in hits if hit[0] is not token]

    def available(self, user_id: int, limit: int, window: int = 3600) -> int:
        """How many more hits fit in the window (without recording any)."""
        with self._lock:
            now = time.monotonic()
            recent = [hit for hit in self._hits[user_id] if now - hit[1] < window]
            self._hits[user_id] = recent
            return max(0, limit - sum(hit[2] for hit in recent))


LOOKUP_BUSY = "You're sending requests very quickly. Try again in a few minutes."


LABEL_REPLY = re.compile(
    r"^(movie|film|show|series|tv(?: show)?)\s+([0-9a-f]{6,40})$",
    re.IGNORECASE,
)


def build_application(
    config: Config,
    service: Service,
    access: Access,
    importer=None,
    address: GuestAddress | None = None,
    subs_worker=None,
    host: DownloadHost | None = None,
) -> Application:
    limiter = Limiter()  # hourly budget: only requests that add a torrent
    lookup_limiter = Limiter()  # loose guard on lookups of any outcome
    claim_user_limiter = Limiter()
    claim_global_limiter = Limiter()
    pending: dict[int, str] = {}  # movie/TV clarify: base title
    pending_follow: dict[int, FollowUp] = {}  # season / more-title follow-up
    pending_picks: dict[int, TitlePick] = {}  # IMDB 1-5 title disambiguation
    app = Application.builder().token(config.token).build()

    def user_id(update: Update) -> int | None:
        user = update.effective_user
        return user.id if user else None

    def _person_name(update: Update) -> str:
        user = update.effective_user
        if user is None:
            return ""
        parts = [user.first_name or "", user.last_name or ""]
        name = " ".join(part for part in parts if part).strip()
        username = user.username
        if username:
            handle = f"@{username}"
            return f"{name} ({handle})" if name else handle
        return name

    async def reply(update: Update, text: str, markup=None) -> None:
        message = update.effective_message
        if not message:
            return
        # Telegram hard limit is 4096; chunk so batch tidy results are not silently cut.
        limit = 3500
        body = text or ""
        if len(body) <= limit:
            await message.reply_text(body, reply_markup=markup)
            return
        chunks = []
        start = 0
        while start < len(body):
            end = min(start + limit, len(body))
            if end < len(body):
                split = body.rfind("\n", start, end)
                if split > start + 500:
                    end = split + 1
            chunks.append(body[start:end])
            start = end
        for index, chunk in enumerate(chunks):
            suffix = f"\n…({index + 1}/{len(chunks)})" if len(chunks) > 1 else ""
            await message.reply_text(
                (chunk + suffix)[:4000],
                reply_markup=markup if index == 0 else None,
            )

    async def allowed(update: Update, owner_only: bool = False) -> bool:
        uid = user_id(update)
        if uid is None:
            return False
        if owner_only and not access.is_owner(uid):
            await reply(update, "Only the owner can do that.")
            return False
        if not access.is_allowed(uid):
            await reply(update, f"You're not on the list yet. Your id is {uid}.")
            return False
        return True

    async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = user_id(update)
        text = HELP
        if uid and access.is_owner(uid):
            text += "\n" + OWNER_HELP
        await reply(update, text)

    async def whoami(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = user_id(update)
        await reply(update, f"Your id is {uid}.")

    async def claim(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = user_id(update)
        if uid is None:
            return
        given = " ".join(context.args).strip()
        if not given:
            await reply(update, "Usage: /claim <setup_secret>")
            return
        if not config.setup_secret_ready:
            await reply(
                update,
                "Set a private setup_secret (16+ characters) in config.yaml, then restart the bot.",
            )
            return
        # Per-account and global buckets slow down guessing of setup_secret.
        if not claim_user_limiter.allow(uid, 3):
            await reply(update, "Too many claim attempts this hour. Try again later.")
            return
        if not claim_global_limiter.allow(0, 8):
            await reply(update, "Too many claim attempts this hour. Try again later.")
            return
        # Digest both sides so length differences do not short-circuit compare_digest.
        expected = hashlib.sha256(config.setup_secret.encode("utf-8")).digest()
        provided = hashlib.sha256(given.encode("utf-8")).digest()
        if not hmac.compare_digest(expected, provided):
            await reply(update, "That claim secret is wrong.")
            return
        await reply(update, access.claim(uid))

    async def allow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update, owner_only=True):
            return
        if not context.args or not context.args[0].isdigit():
            await reply(update, "Usage: /allow 123456")
            return
        await reply(update, access.allow(int(context.args[0])))

    async def deny(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update, owner_only=True):
            return
        if not context.args or not context.args[0].isdigit():
            await reply(update, "Usage: /deny 123456")
            return
        target = int(context.args[0])
        pending.pop(target, None)
        pending_follow.pop(target, None)
        pending_picks.pop(target, None)
        await reply(update, access.deny(target))

    async def users(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update, owner_only=True):
            return
        await reply(update, access.roster())

    async def listing(which: str, update: Update) -> None:
        if not await allowed(update):
            return
        await _starting(update)
        await reply(update, await _work(lambda: service.listing(which)))

    async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update):
            return
        await _starting(update)
        await reply(update, await _work(service.counts))

    async def recent(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update):
            return
        window = "day"
        if context.args:
            window = context.args[0]
        uid = user_id(update) or 0
        reveal = access.is_owner(uid)
        await reply(
            update,
            await _work(lambda: service.recent(window, reveal_paths=reveal)),
        )

    async def scan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update, owner_only=True):
            return
        args = [part.lower() for part in (context.args or [])]
        if args and args[0] in {"full", "plex", "all"}:
            await _refresh_with_progress(update)
            return
        await reply(update, "Reading Plex and the drives...")
        await reply(update, await _work(service.scan))

    async def refresh(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update, owner_only=True):
            return
        await _refresh_with_progress(update)

    async def _refresh_with_progress(update: Update) -> None:
        import asyncio

        uid = user_id(update) or 0
        await reply(update, "Starting a full Plex refresh — I'll post progress here.")
        loop = asyncio.get_running_loop()
        updates: asyncio.Queue[str] = asyncio.Queue()

        def progress(message: str) -> None:
            if message:
                loop.call_soon_threadsafe(updates.put_nowait, message)

        task = asyncio.create_task(
            asyncio.to_thread(lambda: service.refresh_plex(uid, progress=progress))
        )
        while True:
            if task.done():
                # Let call_soon_threadsafe progress callbacks land, then drain.
                await asyncio.sleep(0)
                while not updates.empty():
                    await reply(update, updates.get_nowait())
                await asyncio.sleep(0)
                while not updates.empty():
                    await reply(update, updates.get_nowait())
                break
            try:
                message = await asyncio.wait_for(updates.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            await reply(update, message)
        try:
            final = task.result()
        except Exception:
            log.exception("refresh failed")
            final = "Something went wrong. The details are in the bot log."
        if final:
            await reply(update, final)

    async def remove(update: Update, context: ContextTypes.DEFAULT_TYPE, delete_files: bool) -> None:
        if not await allowed(update, owner_only=True):
            return
        if not context.args:
            await reply(update, "Usage: /rm <id>")
            return
        needle = " ".join(context.args)
        uid = user_id(update) or 0
        await _starting(update)
        await reply(update, await _work(lambda: service.remove(needle, delete_files, uid)))

    async def upgrades(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update, owner_only=True):
            return
        uid = user_id(update) or 0
        await reply(update, await _work(lambda: service.upgrades(uid)))

    async def drop_upgrade(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update, owner_only=True):
            return
        if not context.args:
            await reply(update, "Usage: /drop <id>")
            return
        needle = " ".join(context.args)
        uid = user_id(update) or 0
        await reply(update, await _work(lambda: service.drop_upgrade(needle, uid)))

    async def keep_upgrade(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update, owner_only=True):
            return
        if not context.args:
            await reply(update, "Usage: /keep <id>")
            return
        needle = " ".join(context.args)
        uid = user_id(update) or 0
        await reply(update, await _work(lambda: service.keep_upgrade(needle, uid)))

    async def tidy_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update, owner_only=True):
            return
        uid = user_id(update) or 0
        args = [part.lower() for part in (context.args or [])]
        if not args:
            await reply(update, "Auditing the library...")
            await reply(update, await _work(lambda: service.tidy(uid, refresh=True), tidy=True))
            return
        verb = args[0]
        rest = " ".join(context.args[1:]).strip() if context.args and len(context.args) > 1 else ""
        if verb in {"apply", "do"}:
            needle = rest or (args[1] if len(args) > 1 else "")
            if not needle and len(args) > 1:
                needle = args[1]
            await reply(update, "Working on tidy apply...")
            await reply(update, await _work(lambda: service.tidy_apply(needle, uid), tidy=True))
            return
        if verb in {"skip", "keep"}:
            if not rest:
                await reply(
                    update,
                    "Usage: /tidy skip <id>\n/tidy skip renames all\n/tidy skip weak all",
                )
                return
            await reply(update, await _work(lambda: service.tidy_skip(rest, uid), tidy=True))
            return
        if verb in {"list", "ls", "show"}:
            await reply(update, await _work(lambda: service.tidy_list(rest, uid), tidy=True))
            return
        if verb in {"moves", "renames", "dupes", "weak", "leftovers"}:
            needle = " ".join(part for part in [verb, rest] if part).strip()
            await reply(update, await _work(lambda: service.tidy_list(needle, uid), tidy=True))
            return
        if verb in {"orphans", "orphan"}:
            await reply(update, "Working on orphan scans...")
            await reply(update, await _work(lambda: service.tidy_apply("orphans", uid), tidy=True))
            return
        if verb in {"last", "report", "log"}:
            await reply(update, await _work(lambda: service.tidy_last(uid), tidy=True))
            return
        if verb in {"refresh", "audit"}:
            await reply(update, "Auditing the library...")
            await reply(update, await _work(lambda: service.tidy(uid, refresh=True), tidy=True))
            return
        await reply(
            update,
            "Usage: /tidy\n"
            "/tidy list moves\n"
            "/tidy list renames 41-80\n"
            "/tidy list dupes|weak|orphans|leftovers\n"
            "/tidy moves   /tidy renames   /tidy dupes   /tidy weak   /tidy leftovers\n"
            "/tidy apply <id>\n"
            "/tidy apply dupes\n"
            "/tidy apply weak 20\n"
            "/tidy apply renames 50\n"
            "/tidy apply moves 1-20\n"
            "/tidy apply leftovers 50\n"
            "/tidy orphans\n"
            "/tidy last\n"
            "/tidy skip <id>\n"
            "/tidy skip renames all",
        )

    async def add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = " ".join(context.args)
        await _request(update, query)

    async def plain(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.message.text if update.message and update.message.text else ""
        uid = user_id(update) or 0
        pick = pending_picks.get(uid)
        if pick is not None:
            choice = _pick_index(query, len(pick.options))
            if choice is not None:
                pending_picks.pop(uid, None)
                pending.pop(uid, None)
                pending_follow.pop(uid, None)
                chosen = pick.options[choice]
                await _request(
                    update,
                    f"https://www.imdb.com/title/{chosen.imdb_id}/",
                )
                return
            # Digits outside 1..N: re-show the list instead of treating as a title.
            if re.fullmatch(r"[1-9]\d*", str(query).strip()):
                await reply(update, pick.text)
                return
            # Non-numeric reply abandons the pick list and starts fresh.
            pending_picks.pop(uid, None)
        chosen = kind_word(query)
        if chosen and uid in pending:
            base = pending.pop(uid)
            pending_follow.pop(uid, None)
            pending_picks.pop(uid, None)
            await _request(update, base, chosen)
            return
        follow = pending_follow.pop(uid, None)
        if follow is not None:
            pending.pop(uid, None)
            pending_picks.pop(uid, None)
            combined = combine_follow_up(follow.query, follow.mode, query)
            await _request(update, combined)
            return
        labeled = LABEL_REPLY.fullmatch(query.strip())
        if labeled and importer is not None and access.is_owner(uid):
            kind = "movie" if labeled.group(1).lower() in {"movie", "film"} else "show"
            await _sort(update, kind, labeled.group(2))
            return
        await _request(update, query)

    async def sort_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update, owner_only=True):
            return
        parsed = _sort_args(context.args)
        if parsed is None:
            await reply(update, "Usage: /sort <id> show 2005")
            return
        kind, needle, year = parsed
        await _sort(update, kind, needle, year)

    async def requests_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update, owner_only=True):
            return
        args = [str(arg).lower() for arg in (context.args or [])]
        failures_only = bool(args) and args[0] in {
            "fail", "fails", "failed", "failure", "failures", "bad",
        }
        await reply(
            update,
            await _work(
                lambda: service.recent_requests(failures_only=failures_only)
            ),
        )

    async def boost_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update, owner_only=True):
            return
        uid = user_id(update) or 0
        await _starting(update)
        await reply(update, await _work(lambda: service.boost_stuck(uid)))

    async def import_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update, owner_only=True):
            return
        if importer is None:
            await reply(update, "Moving finished downloads is not set up.")
            return
        await _starting(update)
        await reply(update, "Running an import cycle...")
        notes = await _work(lambda: importer.cycle(notify=False))
        if isinstance(notes, str):
            await reply(update, notes)
            return
        if not notes:
            import asyncio

            reachable = await asyncio.to_thread(_guest_up)
            if not reachable:
                await reply(
                    update,
                    f"{config.host_label} is not reachable. Import skipped.",
                )
                return
            await reply(update, "Import cycle finished. Nothing new to report.")
            return
        await reply(update, "\n\n".join(notes))

    async def subs_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await allowed(update, owner_only=True):
            return
        if subs_worker is None:
            await reply(
                update,
                "OpenSubtitles is not configured. Add an opensubtitles block to config.yaml.",
            )
            return
        args = list(context.args or [])
        verb = (args[0].lower() if args else "status")
        if verb in {"status", "stat", "info"}:
            await reply(update, await _work(subs_worker.status_text))
            return
        if verb in {"once", "run", "cycle"}:
            await _starting(update)
            await reply(update, "Downloading one English subtitle batch...")

            def _run_once():
                results = subs_worker.cycle()
                if not results:
                    return "No videos needed English subtitles in this batch.\n" + (
                        subs_worker.status_text()
                    )
                lines = [f"{item.status}: {item.detail}" for item in results]
                lines.append(subs_worker.status_text())
                return "\n".join(lines)

            await reply(update, await _work(_run_once))
            return
        await reply(update, "Usage: /subs\n/subs once")

    async def _sort(update: Update, kind: str, needle: str, year: int | None = None) -> None:
        if importer is None:
            await reply(update, "Moving finished downloads is not set up.")
            return
        await _starting(update)
        await reply(update, "Checking the drives...")
        await reply(
            update,
            await _work(lambda: importer.label_and_import(needle, kind, year=year)),
        )

    async def choose(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        callback = update.callback_query
        if callback is None:
            return
        await callback.answer()
        data = callback.data or ""
        kind = data.split(":", 1)[1] if data.startswith("kind:") else ""
        if kind not in {"movie", "show"}:
            return
        uid = user_id(update) or 0
        stored = pending.get(uid)
        if not stored:
            await reply(update, "Send the title again.")
            return
        pending_picks.pop(uid, None)
        pending_follow.pop(uid, None)
        await _request(update, stored, kind)

    async def _request(update: Update, query: str, kind: str | None = None) -> None:
        if not await allowed(update):
            return
        uid = user_id(update) or 0
        is_owner = access.is_owner(uid)
        # Visible budget: spent only when a request actually adds a torrent
        # (see Service.request). Lookups that add nothing never use it.
        limit = 30 if is_owner else config.guest_hourly_limit
        # Separate, loose guard so lookups that add nothing cannot flood the
        # search services. Never shown as "your requests".
        lookup_limit = config.guest_lookup_limit * (5 if is_owner else 1)
        if _needs_choice(query, kind):
            if not lookup_limiter.allow(uid, lookup_limit):
                await reply(update, LOOKUP_BUSY)
                return
            matches = await _work(lambda: suggest_identities(query, limit=5))
            if isinstance(matches, str):
                # _work returns an error string when search/IMDB fails hard.
                await reply(update, matches)
                return
            matches = list(matches or [])
            if len(matches) == 1:
                query = f"https://www.imdb.com/title/{matches[0].imdb_id}/"
                kind = None
            elif len(matches) >= 2:
                text = format_title_picks(matches)
                pick = TitlePick(query.strip(), text, tuple(matches))
                pending_picks[uid] = pick
                pending.pop(uid, None)
                pending_follow.pop(uid, None)
                _log_bot_clarify(service, query, uid, _person_name(update))
                await reply(update, text)
                return
            else:
                pending[uid] = query.strip()
                pending_follow.pop(uid, None)
                pending_picks.pop(uid, None)
                _log_bot_clarify(service, query, uid, _person_name(update))
                await reply(update, _clarify_text(query), CHOOSE)
                return
            lookup_paid = True
        else:
            lookup_paid = False
        # Collection / "all seasons" sweeps fan out many nested lookups, so they
        # weigh more on the lookup guard. Picking "TV show" on a bare title also
        # fills all seasons.
        preview = parse_request(query)
        title = " ".join(
            str(preview.franchise or " ".join(preview.tokens)).split()
        )
        film = bool(all_of_me_title(title) or film_show_title(title))
        # Film exceptions stay a single lookup even if the user picked TV show.
        fills_show = (
            kind == "show"
            and preview.season is None
            and preview.episode is None
            and not film
        )
        cost = 10 if (preview.collection or fills_show) and not film else 1
        owed = cost - (1 if lookup_paid else 0)
        if owed > 0 and not lookup_limiter.allow(uid, lookup_limit, cost=owed):
            await reply(update, LOOKUP_BUSY)
            return
        budget = RequestBudget(
            limit=limit,
            reserve=lambda: limiter.reserve(uid, limit),
            release=lambda token: limiter.refund(uid, token),
        )
        await reply(update, "Checking the library...")
        result = await _work(
            lambda: service.request(
                query, kind=kind, as_guest=not is_owner, user_id=uid, budget=budget,
                requester_name=_person_name(update),
            )
        )
        if isinstance(result, Clarify):
            pending[uid] = result.query
            pending_follow.pop(uid, None)
            pending_picks.pop(uid, None)
            markup = CHOOSE if result.with_choose else None
            await reply(update, result.text, markup)
            return
        if isinstance(result, TitlePick):
            pending_picks[uid] = result
            pending.pop(uid, None)
            pending_follow.pop(uid, None)
            await reply(update, result.text)
            return
        if isinstance(result, FollowUp):
            pending_follow[uid] = result
            pending.pop(uid, None)
            pending_picks.pop(uid, None)
            await reply(update, result.text)
            return
        pending.pop(uid, None)
        pending_follow.pop(uid, None)
        pending_picks.pop(uid, None)
        await reply(update, result)

    download_host = host or DownloadHost(config, address)

    def _guest_up() -> bool:
        return download_host.reachable()

    async def _starting(update: Update) -> None:
        import asyncio

        reachable = await asyncio.to_thread(_guest_up)
        if not reachable:
            await reply(update, download_host.starting_message())

    async def _work(func, *, tidy: bool = False):
        import asyncio

        try:
            return await asyncio.to_thread(func)
        except DelugeError as exc:
            log.warning("deluge: %s: %s", type(exc).__name__, exc, exc_info=True)
            emit("bot.error", status="error", kind="deluge", error=public_error(exc))
            return public_error(exc)
        except OSError as exc:
            if tidy or str(exc).startswith("Plex database"):
                log.warning("plex/tidy failed: %s", exc, exc_info=True)
                emit("bot.error", status="error", kind="plex", error=public_error(exc))
                return public_error(exc)
            log.warning(
                "search failed (%s): %s", type(exc).__name__, exc, exc_info=True,
            )
            emit("bot.error", status="error", kind="search", error=public_error(exc))
            return "The search index didn't answer. Try again in a minute."
        except (urllib.error.URLError, TimeoutError) as exc:
            log.warning(
                "search failed (%s): %s", type(exc).__name__, exc, exc_info=True,
            )
            emit("bot.error", status="error", kind="search", error=public_error(exc))
            return "The search index didn't answer. Try again in a minute."
        except Exception as exc:
            log.exception("request failed")
            emit("bot.error", status="error", kind="request", error=public_error(exc))
            return "Something went wrong. The details are in the bot log."

    async def active(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await listing("active", update)

    async def queue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await listing("queued", update)

    async def done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await listing("done", update)

    async def rm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await remove(update, context, False)

    async def rmdata(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await remove(update, context, True)

    app.add_handler(CommandHandler("start", help_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("whoami", whoami))
    app.add_handler(CommandHandler("claim", claim))
    app.add_handler(CommandHandler("allow", allow))
    app.add_handler(CommandHandler("deny", deny))
    app.add_handler(CommandHandler("users", users))
    app.add_handler(CommandHandler("active", active))
    app.add_handler(CommandHandler("queue", queue))
    app.add_handler(CommandHandler("done", done))
    app.add_handler(CommandHandler("recent", recent))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("scan", scan))
    app.add_handler(CommandHandler("refresh", refresh))
    app.add_handler(CommandHandler("add", add))
    app.add_handler(CommandHandler("sort", sort_cmd))
    app.add_handler(CommandHandler("import", import_cmd))
    app.add_handler(CommandHandler("subs", subs_cmd))
    app.add_handler(CommandHandler("boost", boost_cmd))
    app.add_handler(CommandHandler("requests", requests_cmd))
    app.add_handler(CommandHandler("rm", rm))
    app.add_handler(CommandHandler("rmdata", rmdata))
    app.add_handler(CommandHandler("upgrades", upgrades))
    app.add_handler(CommandHandler("drop", drop_upgrade))
    app.add_handler(CommandHandler("keep", keep_upgrade))
    app.add_handler(CommandHandler("tidy", tidy_cmd))
    app.add_handler(CallbackQueryHandler(choose, pattern=r"^kind:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, plain))
    return app


def _sort_args(args) -> tuple[str, str, int | None] | None:
    if not args or len(args) not in {2, 3}:
        return None
    kinds = {"movie": "movie", "film": "movie", "show": "show", "series": "show", "tv": "show"}
    year = None
    tokens = [str(arg) for arg in args]
    if len(tokens) == 3:
        years = [token for token in tokens if re.fullmatch(r"(?:19|20)\d{2}", token)]
        if len(years) != 1:
            return None
        year = int(years[0])
        tokens = [token for token in tokens if token != years[0]]
    left, right = tokens[0].lower(), tokens[1].lower()
    if left in kinds and re.fullmatch(r"[0-9a-f]{6,40}", right):
        return kinds[left], right, year
    if right in kinds and re.fullmatch(r"[0-9a-f]{6,40}", left):
        return kinds[right], left, year
    return None


def _needs_choice(query: str, kind: str | None) -> bool:
    if kind in {"movie", "show"}:
        return False
    parsed = parse_request(query)
    return parsed.imdb_id is None and parsed.kind not in {"movie", "show"}


def _pick_index(text: str, count: int) -> int | None:
    """0-based index when ``text`` is a bare 1..count reply."""
    raw = str(text or "").strip()
    if not re.fullmatch(r"[1-5]", raw):
        return None
    index = int(raw) - 1
    if index < 0 or index >= max(0, int(count)):
        return None
    return index


def _clarify_text(query: str) -> str:
    shown = " ".join(query.split())
    if len(shown) > 80:
        shown = shown[:77] + "..."
    return (
        f'I couldn\'t tell whether "{shown}" is a movie or a TV show.\n'
        'Or send "Title movie", "Title tv show", "Title S01", or an IMDB link.'
    )


def _log_bot_clarify(service: Service, query: str, user_id: int, requester: str) -> None:
    """Record movie/TV clarifies that never reach Service.request."""
    raw = " ".join(redact_paths(str(query or "")).split())
    if len(raw) > 200:
        raw = raw[:199] + "…"
    title = " ".join(redact_paths(str(query or "")).split())
    if len(title) > 120:
        title = title[:119] + "…"
    emit(
        "request",
        status="clarify",
        outcome="clarify",
        title=title or None,
        query=raw or None,
        user_id=user_id or None,
        requester=requester or None,
        queued=0,
    )
    outcomes = getattr(service, "outcomes_log", None)
    if outcomes is None:
        return
    try:
        outcomes.record(
            outcome="clarify",
            query=raw or title or "",
            title=title or None,
            user_id=user_id or None,
            queued=0,
        )
    except Exception:
        log.warning("request outcome log failed", exc_info=True)
