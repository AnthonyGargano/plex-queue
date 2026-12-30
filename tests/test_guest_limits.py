"""Guest limits: budget is spent only on added torrents; caps are per requester."""

from __future__ import annotations

from plex_queue import bot
from plex_queue.bot import Limiter
from plex_queue.errors import public_error, redact_paths
from plex_queue.config import load_config
from plex_queue.ledger import Ledger
from plex_queue.library import Library
from plex_queue.models import Copy, Hit, Torrent
from plex_queue.place import Label
from plex_queue.service import RequestBudget, Service

OWNER = 1
ALICE = 11
BOB = 22


class _Search:
    def __init__(self, hits):
        self.hits = hits
        self.searched = 0

    def search(self, query, match_as=None):
        self.searched += 1
        return list(self.hits)


class _Deluge:
    def __init__(self, torrents=None):
        self.torrents = list(torrents or [])
        self.added = []

    def list_torrents(self):
        return list(self.torrents)

    def add_magnet(self, magnet):
        self.added.append(magnet)
        digest = magnet.split("btih:")[1].split("&")[0]
        self.torrents.append(Torrent(digest, "queued", "Downloading", 0.0, 0, 0))


class _Budget:
    """A real Limiter behind a RequestBudget, like the bot wires it."""

    def __init__(self, uid, limit):
        self.limiter = Limiter()
        self.uid = uid
        self.limit = limit
        self.budget = RequestBudget(
            limit=limit,
            reserve=lambda: self.limiter.reserve(uid, limit),
            release=lambda token: self.limiter.refund(uid, token),
        )

    @property
    def left(self):
        return self.limiter.available(self.uid, self.limit)


def _service(tmp_path, deluge, hits, *, copies=None, max_active=3):
    library = Library(None, [])
    library.loaded = True
    library.copies = list(copies or [])
    ledger = Ledger(tmp_path / "imports.json")
    service = Service(
        library, _Search(hits), deluge, ledger=ledger, guest_max_active=max_active,
    )
    return service, ledger


def _hit(title, digest, year=2019, quality="1080p"):
    return Hit(f"{title.replace(' ', '.')}.{year}.{quality}", digest * 40, 20, 1)


def _busy(digest):
    return Torrent(digest * 40, "Busy", "Downloading", 10.0, 0, 0)


def _own(ledger, digest, uid):
    """Record who added a torrent, the way a real add does."""
    ledger.remember(digest, Label("movie", "Busy", 2019), requested_by=uid)


def test_other_peoples_downloads_do_not_block_a_guest(tmp_path):
    deluge = _Deluge([_busy("1"), _busy("2"), _busy("3"), _busy("4")])
    service, ledger = _service(tmp_path, deluge, [_hit("Example Story", "b")])
    # Owner queued all four; none were added by the guest.
    for digest in "1234":
        _own(ledger, digest * 40, OWNER)
    text = service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
    )
    assert "queued" in text.lower()
    assert len(deluge.added) == 1
    assert ledger.state("b" * 40)["requested_by"] == ALICE


def test_guest_is_capped_by_their_own_downloads(tmp_path):
    deluge = _Deluge([_busy("1"), _busy("2"), _busy("3"), _busy("4")])
    service, ledger = _service(tmp_path, deluge, [_hit("Example Story", "b")])
    for digest in "123":
        _own(ledger, digest * 40, ALICE)
    _own(ledger, "4" * 40, BOB)
    text = service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
    )
    assert "guest limit" in text.lower()
    assert deluge.added == []
    # Bob has only one of his own, so he can still add.
    bob = service.request("Example Story", kind="movie", as_guest=True, user_id=BOB)
    assert "queued" in bob.lower()
    assert len(deluge.added) == 1


def test_finished_downloads_free_a_guest_slot(tmp_path):
    done = Torrent("1" * 40, "Done", "Seeding", 100.0, 0, 0)
    deluge = _Deluge([done, _busy("2"), _busy("3")])
    service, ledger = _service(
        tmp_path, deluge, [_hit("Example Story", "b")], max_active=3,
    )
    for digest in "123":
        _own(ledger, digest * 40, ALICE)
    text = service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
    )
    assert "queued" in text.lower()


def test_torrents_without_a_recorded_requester_count_for_nobody(tmp_path):
    deluge = _Deluge([_busy("1"), _busy("2"), _busy("3")])
    service, _ledger = _service(tmp_path, deluge, [_hit("Example Story", "b")])
    text = service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
    )
    assert "queued" in text.lower()


def test_without_a_user_id_the_cap_stays_global(tmp_path):
    deluge = _Deluge([_busy("1"), _busy("2"), _busy("3")])
    service, _ledger = _service(tmp_path, deluge, [_hit("Example Story", "b")])
    text = service.request("Example Story", kind="movie", as_guest=True)
    assert "guest limit" in text.lower()
    assert deluge.added == []


def test_cap_of_zero_means_no_guest_cap(tmp_path):
    deluge = _Deluge([_busy("1"), _busy("2"), _busy("3"), _busy("4")])
    service, ledger = _service(
        tmp_path, deluge, [_hit("Example Story", "b")], max_active=0,
    )
    for digest in "1234":
        _own(ledger, digest * 40, ALICE)
    text = service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
    )
    assert "queued" in text.lower()


def test_an_already_queued_torrent_keeps_its_original_requester(tmp_path):
    existing = Torrent("b" * 40, "Example.Story.2019.1080p", "Downloading", 40.0, 0, 0)
    deluge = _Deluge([existing])
    service, ledger = _service(tmp_path, deluge, [_hit("Example Story", "b")])
    _own(ledger, "b" * 40, OWNER)
    text = service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
    )
    assert "already in deluge" in text.lower()
    assert deluge.added == []
    assert ledger.state("b" * 40)["requested_by"] == OWNER


def test_lookup_that_adds_nothing_does_not_spend_the_budget(tmp_path):
    have = Copy("movie", "Example Story", 2019, None, None, None, 1080, "x.mkv")
    deluge = _Deluge()
    service, _ledger = _service(
        tmp_path, deluge, [_hit("Example Story", "b")], copies=[have],
    )
    spent = _Budget(ALICE, 2)
    for _ in range(5):
        text = service.request(
            "Example Story", kind="movie", as_guest=True, user_id=ALICE,
            budget=spent.budget,
        )
        assert "already on plex" in text.lower()
    assert spent.left == 2
    assert deluge.added == []


def test_nothing_found_does_not_spend_the_budget(tmp_path):
    deluge = _Deluge()
    service, _ledger = _service(tmp_path, deluge, [])
    spent = _Budget(ALICE, 2)
    text = service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
        budget=spent.budget,
    )
    assert "nothing" in text.lower()
    assert spent.left == 2


def test_an_added_torrent_spends_one_request(tmp_path):
    deluge = _Deluge()
    service, _ledger = _service(tmp_path, deluge, [_hit("Example Story", "b")])
    spent = _Budget(ALICE, 2)
    text = service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
        budget=spent.budget,
    )
    assert "queued" in text.lower()
    assert spent.left == 1


def test_spent_budget_blocks_adds_but_still_answers_plex_hits(tmp_path):
    have = Copy("movie", "Owned Film", 2018, None, None, None, 1080, "owned.mkv")
    deluge = _Deluge()
    service, _ledger = _service(
        tmp_path, deluge, [_hit("Example Story", "b")], copies=[have],
    )
    spent = _Budget(ALICE, 1)
    assert spent.limiter.allow(ALICE, 1)  # last request of the hour already used
    blocked = service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
        budget=spent.budget,
    )
    assert "limit of 1" in blocked
    assert deluge.added == []
    owned = service.request(
        "Owned Film 2018", kind="movie", as_guest=True, user_id=ALICE,
        budget=spent.budget,
    )
    assert "already on plex" in owned.lower()


def test_season_episode_batch_spends_a_single_request(tmp_path):
    deluge = _Deluge()
    hits = [
        Hit("Example.Show.S01E01.1080p", "c" * 40, 30, 1),
        Hit("Example.Show.S01E02.1080p", "d" * 40, 30, 1),
        Hit("Example.Show.S01E03.1080p", "e" * 40, 30, 1),
    ]
    service, ledger = _service(tmp_path, deluge, hits, max_active=5)
    spent = _Budget(ALICE, 2)
    text = service.request(
        "Example Show S01", kind="show", as_guest=True, user_id=ALICE,
        budget=spent.budget,
    )
    assert "queued 3 episode" in text.lower()
    assert len(deluge.added) == 3
    assert spent.left == 1
    for digest in "cde":
        assert ledger.state(digest * 40)["requested_by"] == ALICE


def test_a_request_charged_once_may_keep_adding_when_the_budget_runs_out(tmp_path):
    deluge = _Deluge()
    hits = [
        Hit("Example.Show.S01E01.1080p", "c" * 40, 30, 1),
        Hit("Example.Show.S01E02.1080p", "d" * 40, 30, 1),
    ]
    service, _ledger = _service(tmp_path, deluge, hits, max_active=5)
    spent = _Budget(ALICE, 1)
    text = service.request(
        "Example Show S01", kind="show", as_guest=True, user_id=ALICE,
        budget=spent.budget,
    )
    assert "queued 2 episode" in text.lower()
    assert len(deluge.added) == 2
    assert spent.left == 0


def test_owner_budget_is_spent_the_same_way(tmp_path):
    deluge = _Deluge()
    service, ledger = _service(tmp_path, deluge, [_hit("Example Story", "b")])
    spent = _Budget(OWNER, 30)
    text = service.request(
        "Example Story", kind="movie", as_guest=False, user_id=OWNER,
        budget=spent.budget,
    )
    assert "queued" in text.lower()
    assert spent.left == 29
    assert ledger.state("b" * 40)["requested_by"] == OWNER


def test_budget_context_does_not_leak_between_requests(tmp_path):
    deluge = _Deluge()
    service, _ledger = _service(tmp_path, deluge, [_hit("Example Story", "b")])
    spent = _Budget(ALICE, 3)
    service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
        budget=spent.budget,
    )
    assert service._ctx() is None


def test_a_failed_add_gives_the_budget_slot_back(tmp_path):
    class Broken(_Deluge):
        def add_magnet(self, magnet):
            raise RuntimeError("deluge went away")

    service, _ledger = _service(tmp_path, Broken(), [_hit("Example Story", "b")])
    spent = _Budget(ALICE, 2)
    try:
        service.request(
            "Example Story", kind="movie", as_guest=True, user_id=ALICE,
            budget=spent.budget,
        )
    except RuntimeError:
        pass
    assert spent.left == 2


def test_a_ledger_failure_after_a_real_add_keeps_the_slot_spent(tmp_path):
    deluge = _Deluge()
    service, ledger = _service(tmp_path, deluge, [_hit("Example Story", "b")])

    def broken(*args, **kwargs):
        raise OSError("disk full")

    ledger.remember = broken
    spent = _Budget(ALICE, 2)
    text = service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
        budget=spent.budget,
    )
    assert "queued" in text.lower()
    assert len(deluge.added) == 1  # Deluge really has it
    assert spent.left == 1  # so the hour still pays for it


def test_a_refund_only_removes_its_own_hit(monkeypatch):
    monkeypatch.setattr(bot.time, "monotonic", lambda: 100.0)
    limiter = Limiter()
    first = limiter.reserve(5, 3)
    second = limiter.reserve(5, 3)
    assert first is not None and second is not None
    assert first is not second
    assert limiter.available(5, 3) == 1
    limiter.refund(5, first)
    assert limiter.available(5, 3) == 2
    limiter.refund(5, first)  # already given back: nothing more is removed
    assert limiter.available(5, 3) == 2
    limiter.refund(5, 0.0)  # unknown token: ignored
    assert limiter.available(5, 3) == 2
    # The other in-flight hit was never touched; giving it back frees the last slot.
    limiter.refund(5, second)
    assert limiter.available(5, 3) == 3


def test_limiter_refunds_the_full_cost_only_for_the_correct_user(monkeypatch):
    monkeypatch.setattr(bot.time, "monotonic", lambda: 100.0)
    limiter = Limiter()
    first = limiter.reserve(ALICE, 5, cost=3)
    second = limiter.reserve(ALICE, 5, cost=2)
    other = limiter.reserve(BOB, 5, cost=2)
    assert first is not None and second is not None and other is not None
    assert limiter.available(ALICE, 5) == 0
    assert limiter.reserve(ALICE, 5) is None
    limiter.refund(BOB, first)
    assert limiter.available(BOB, 5) == 3
    limiter.refund(ALICE, first)
    limiter.refund(ALICE, first)
    assert limiter.available(ALICE, 5) == 3
    limiter.refund(ALICE, second)
    assert limiter.available(ALICE, 5) == 5


def test_limiter_expired_reservation_cannot_refund_a_new_one(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(bot.time, "monotonic", lambda: clock[0])
    limiter = Limiter()
    expired = limiter.reserve(ALICE, 3, window=10, cost=2)
    assert expired is not None
    clock[0] += 10
    current = limiter.reserve(ALICE, 3, window=10, cost=2)
    assert current is not None
    limiter.refund(ALICE, expired)
    assert limiter.available(ALICE, 3, window=10) == 1
    limiter.refund(ALICE, current)
    assert limiter.available(ALICE, 3, window=10) == 3


def test_reserve_returns_none_when_full():
    limiter = Limiter()
    assert limiter.reserve(9, 1) is not None
    assert limiter.reserve(9, 1) is None


def test_guest_cap_block_does_not_use_the_budget(tmp_path):
    deluge = _Deluge([_busy("1"), _busy("2"), _busy("3")])
    service, ledger = _service(tmp_path, deluge, [_hit("Example Story", "b")])
    for digest in "123":
        _own(ledger, digest * 40, ALICE)
    spent = _Budget(ALICE, 2)
    text = service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
        budget=spent.budget,
    )
    assert "guest limit" in text.lower()
    assert spent.left == 2


def test_budget_is_not_spent_twice_when_the_slot_was_used(tmp_path):
    deluge = _Deluge()
    service, _ledger = _service(tmp_path, deluge, [_hit("Example Story", "b")])
    spent = _Budget(ALICE, 3)
    service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
        budget=spent.budget,
    )
    assert spent.left == 2


def test_mark_cannot_rewrite_who_added_a_torrent(tmp_path):
    ledger = Ledger(tmp_path / "imports.json")
    digest = "ab" * 20
    ledger.remember(digest, Label("movie", "Example Story", 2019), requested_by=ALICE)
    ledger.mark(digest, status="copied", requested_by=BOB)
    state = ledger.state(digest)
    assert state["requested_by"] == ALICE
    assert state["status"] == "copied"


def test_limiter_available_does_not_record_a_hit():
    limiter = Limiter()
    assert limiter.available(7, 2) == 2
    assert limiter.available(7, 2) == 2
    assert limiter.allow(7, 2)
    assert limiter.available(7, 2) == 1
    assert limiter.allow(7, 2)
    assert limiter.available(7, 2) == 0
    assert not limiter.allow(7, 2)


class _Access:
    def __init__(self, owner):
        self.owner_id = owner

    def is_owner(self, user_id):
        return self.owner_id != 0 and int(user_id) == int(self.owner_id)


def test_guest_add_tells_the_owner_it_is_new(tmp_path):
    notes = []
    service, _ledger = _service(tmp_path, _Deluge(), [_hit("Example Story", "b")])
    service.access = _Access(OWNER)
    service.on_guest_add = notes.append
    text = service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
        requester_name="iris",
    )
    assert "queued" in text.lower()
    assert notes == ["iris requested Example Story.\nNew — not in the library."]


def test_guest_upgrade_tells_the_owner_it_replaces_a_lower_copy(tmp_path):
    notes = []
    old = Copy(
        "movie", "Example Story", 2019, None, None, None, 720,
        "old.mkv", ("example", "story"),
    )
    service, _ledger = _service(
        tmp_path, _Deluge(), [_hit("Example Story", "b")], copies=[old],
    )
    service.access = _Access(OWNER)
    service.on_guest_add = notes.append
    text = service.request(
        "Example Story", kind="movie", as_guest=True, user_id=BOB,
        requester_name="Bob",
    )
    assert "720" in text or "upgrade" in text.lower() or "queued" in text.lower()
    assert notes == ["Bob requested Example Story.\nReplacing a 720p copy."]


def test_owner_add_and_already_owned_do_not_ping(tmp_path):
    notes = []
    service, _ledger = _service(tmp_path, _Deluge(), [_hit("Example Story", "b")])
    service.access = _Access(OWNER)
    service.on_guest_add = notes.append
    service.request(
        "Example Story", kind="movie", user_id=OWNER, requester_name="Anthony",
    )
    owned = Copy(
        "movie", "Other Story", 2019, None, None, None, 1080,
        "have.mkv", ("other", "story"),
    )
    service.library.copies = [owned]
    service.request(
        "Other Story", kind="movie", as_guest=True, user_id=ALICE,
        requester_name="iris",
    )
    assert notes == []


def test_guest_ping_redacts_a_path_in_the_name(tmp_path):
    notes = []
    service, _ledger = _service(tmp_path, _Deluge(), [_hit("Example Story", "d")])
    service.access = _Access(OWNER)
    service.on_guest_add = notes.append
    service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
        requester_name=r"iris D:\Movies\secret",
    )
    assert notes
    assert "D:\\" not in notes[0]
    assert "[path]" in notes[0]


def test_redact_paths_covers_windows_and_linux_library_mounts():
    assert "D:\\" not in redact_paths(r"D:\Movies\Example")
    assert "C:/" not in redact_paths("C:/Users/secret")
    assert "[path]" in redact_paths("C:/Users/secret")
    assert redact_paths("see /mnt/shows/Bob") == "see [path]"
    assert redact_paths("see /media/tv/Bob") == "see [path]"
    assert redact_paths("/Volumes/Media/Bob") == "[path]"
    assert "TV Shows" not in redact_paths(r"could not trash E:\TV Shows\Film.mkv")
    assert redact_paths(r"could not trash E:\TV Shows\Film.mkv") == "could not trash [path]"
    assert redact_paths(r"Could not copy E:\TV Shows\Film.mkv: disk full") == (
        "Could not copy [path]: disk full"
    )
    link = "https://www.imdb.com/title/tt0133093/ tv show"
    assert redact_paths(link) == link
    assert "imdb.com" in public_error(link)


def test_failed_ledger_write_is_recorded_on_the_next_look(tmp_path):
    deluge = _Deluge()
    service, ledger = _service(
        tmp_path, deluge, [_hit("Example Story", "b")], max_active=1,
    )
    original = ledger.remember

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    ledger.remember = boom
    text = service.request("Example Story", kind="movie", as_guest=True, user_id=ALICE)
    assert "queued" in text.lower()
    ledger.remember = original
    service.request("Example Story", kind="movie", as_guest=True, user_id=ALICE)
    digest = "b" * 40
    assert ledger.state(digest)["requested_by"] == ALICE
    service._orphan_adds.clear()
    assert service.guest_active_count(user_id=ALICE) == 1


def test_failed_ledger_write_still_counts_toward_the_guest_cap(tmp_path):
    deluge = _Deluge()
    hits = {
        "example": [_hit("Example Story", "b")],
        "other": [_hit("Other Story", "c")],
    }

    class Search:
        def search(self, query, match_as=None):
            key = "other" if "other" in query.lower() else "example"
            return list(hits[key])

    library = Library(None, [])
    library.loaded = True
    library.copies = []
    ledger = Ledger(tmp_path / "imports.json")
    service = Service(
        library, Search(), deluge, ledger=ledger, guest_max_active=1,
    )

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    ledger.remember = boom
    text = service.request("Example Story", kind="movie", as_guest=True, user_id=ALICE)
    assert "queued" in text.lower()
    assert len(deluge.added) == 1
    service._orphan_adds.clear()
    fresh = Service(
        library, Search(), deluge, ledger=ledger, guest_max_active=1,
    )
    assert fresh.guest_active_count(user_id=ALICE) == 1
    text = service.request("Other Story", kind="movie", as_guest=True, user_id=ALICE)
    assert "guest limit" in text.lower()
    assert len(deluge.added) == 1


def test_guest_add_notification_failure_still_queues(tmp_path):
    def boom(_text):
        raise RuntimeError("Telegram notify failed: URLError")

    service, _ledger = _service(tmp_path, _Deluge(), [_hit("Example Story", "c")])
    service.access = _Access(OWNER)
    service.on_guest_add = boom
    text = service.request(
        "Example Story", kind="movie", as_guest=True, user_id=ALICE,
        requester_name="iris\nnot a second line",
    )
    assert "queued" in text.lower()


def test_config_zero_disables_the_active_cap_and_blank_uses_defaults(tmp_path):
    path = tmp_path / "config.yaml"
    key = str(tmp_path / "id_ed25519").replace("\\", "/")
    ssh = f"deluge:\n  ssh:\n    key_path: '{key}'\n"
    path.write_text(
        "telegram:\n  token: x\n  guest_max_active: 0\n  guest_hourly_limit: 8\n" + ssh,
        encoding="utf-8",
    )
    config = load_config(path)
    assert config.guest_max_active == 0
    assert config.guest_hourly_limit == 8
    assert config.guest_lookup_limit == 60
    path.write_text("telegram:\n  token: x\n" + ssh, encoding="utf-8")
    config = load_config(path)
    assert config.guest_max_active == 3
    assert config.guest_hourly_limit == 5
