"""Season and episode evidence must agree before destructive cleanup or retirement."""

from pathlib import Path

from plex_queue.access import Access
from plex_queue.boost import clear_boost_siblings, title_group_key_for_torrent
from plex_queue.config import Config
from plex_queue.identity import replace_path_confirms_series
from plex_queue.ledger import Ledger
from plex_queue.library import Library
from plex_queue.models import Copy, Torrent
from plex_queue.place import Label
from plex_queue.service import Service


class _Deluge:
    def __init__(self, torrents=None):
        self.torrents = list(torrents or [])
        self.removed = []

    def list_torrents(self):
        return list(self.torrents)

    def remove_hash(self, digest):
        self.removed.append(digest)
        self.torrents = [
            item for item in self.torrents if item.hash.lower() != digest.lower()
        ]


def _config(tmp_path: Path, owner_id: int = 7) -> Config:
    return Config(
        path=tmp_path / "config.yaml",
        token="token",
        setup_secret="secret-secret-16",
        owner_id=owner_id,
        allowed_user_ids=(),
        deluge_username="localclient",
        deluge_password="pw",
        deluge_download_location="",
        ssh_host="127.0.0.1",
        ssh_user="ttt",
        ssh_key=tmp_path / "key",
        ssh_local_port=15884,
        ssh_remote_port=58846,
        ssh_known_hosts=tmp_path / "known_hosts",
        ssh_allow_tofu=False,
        min_height=1080,
        plex_db=None,
        roots=(),
        search_endpoint="https://example.test/q.php",
        vm_name="UbuntuClean",
        data_dir=tmp_path / "data",
        movie_dirs=(),
        show_dirs=(),
        trash_dir=None,
        import_margin=0,
        import_every=600,
        tidy_auto=False,
        tidy_history_keep=2000,
        tidy_buckets={},
        guest_hourly_limit=5,
        guest_max_active=3,
        otel_enabled=False,
        otel_endpoint="http://127.0.0.1:4317",
        otel_service_name="plex-queue",
    )


def test_identical_season_5_labels_do_not_group_a_season_6_release_name(tmp_path):
    ledger = Ledger(tmp_path / "imports.json")
    season5 = "a1" * 20
    mislabeled = "a2" * 20
    ledger.remember(season5, Label("show", "Doctor Who", 2005, season=5))
    ledger.remember(mislabeled, Label("show", "Doctor Who", 2005, season=5))
    ledger.link_boost_members(season5, [mislabeled])
    finished = Torrent(season5, "Doctor.Who.2005.S05.1080p", "Seeding", 100, 0, 0)
    sibling = Torrent(mislabeled, "Doctor.Who.2005.S06.1080p", "Downloading", 10, 0, 0)
    assert title_group_key_for_torrent(ledger, finished) != title_group_key_for_torrent(
        ledger, sibling,
    )
    deluge = _Deluge([finished, sibling])
    notes = clear_boost_siblings(ledger, deluge, season5)
    assert mislabeled not in deluge.removed
    assert season5 not in deluge.removed
    assert notes == [] or all("Removed" not in note for note in notes)


def test_split_season_episode_marker_still_blocks_a_different_episode(tmp_path):
    ledger = Ledger(tmp_path / "imports.json")
    finished_hash = "a3" * 20
    sibling_hash = "a4" * 20
    ledger.remember(
        finished_hash, Label("show", "Doctor Who", 2005, season=5, episode=3),
    )
    ledger.remember(
        sibling_hash, Label("show", "Doctor Who", 2005, season=5, episode=3),
    )
    ledger.link_boost_members(finished_hash, [sibling_hash])
    deluge = _Deluge([
        Torrent(finished_hash, "Doctor.Who.2005.S05E03.1080p", "Seeding", 100, 0, 0),
        Torrent(sibling_hash, "Doctor.Who.2005.S05.E04.1080p", "Downloading", 10, 0, 0),
    ])
    notes = clear_boost_siblings(ledger, deluge, finished_hash)
    assert sibling_hash not in deluge.removed
    assert notes == [] or all("Removed" not in note for note in notes)


def test_confirmed_season_5_alternates_are_still_removed_after_cleanup(tmp_path):
    ledger = Ledger(tmp_path / "imports.json")
    finished_hash = "b1" * 20
    sibling_hash = "b2" * 20
    ledger.remember(finished_hash, Label("show", "Doctor Who", 2005, season=5))
    ledger.remember(sibling_hash, Label("show", "Doctor Who", 2005, season=5))
    ledger.link_boost_members(finished_hash, [sibling_hash])
    deluge = _Deluge([
        Torrent(finished_hash, "Doctor.Who.2005.S05.1080p", "Seeding", 100, 0, 0),
        Torrent(sibling_hash, "Doctor.Who.2005.COMPLETE.S05.720p", "Downloading", 10, 0, 0),
    ])
    notes = clear_boost_siblings(ledger, deluge, finished_hash)
    assert sibling_hash in deluge.removed
    assert finished_hash not in deluge.removed
    assert any("Removed incomplete alternate" in note for note in notes)


def test_season_5_episode_upgrade_does_not_retire_a_season_6_episode(
    tmp_path, monkeypatch,
):
    shows = tmp_path / "Shows"
    old = shows / "Doctor Who (2005)" / "Season 06" / "Doctor Who - S06E03.avi"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"sd")
    new = shows / "Doctor Who (2005)" / "Season 05" / "Doctor.Who.2005.S05E03.1080p.mkv"
    new.parent.mkdir(parents=True)
    new.write_bytes(b"hd")
    trash = tmp_path / "trash"
    trash.mkdir()
    digest = "c1" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(
        digest,
        Label("show", "Doctor Who", 2005, season=5, episode=3),
        replace_path=str(old),
        replace_height=480,
    )
    ledger.mark(
        digest,
        status="imported",
        dest=str(new.parent),
        new_paths=[str(new)],
        upgrade_status="pending",
        new_height=1080,
    )
    library = Library(None, [shows])
    library.loaded = True
    library.copies = [
        Copy(
            "episode", "A Good Man Goes to War", 2005, "Doctor Who",
            6, 3, 480, str(old),
        ),
    ]
    assert replace_path_confirms_series(
        2005, str(old), library=library, title="Doctor Who", season=5, episode=3,
    ) is False
    retired = []

    def capture(drops, *args, **kwargs):
        retired.extend(Path(path) for path in drops)
        raise AssertionError("season-conflicting replacement path reached retirement")

    monkeypatch.setattr("plex_queue.service.retire_replaced_files", capture)
    service = Service(
        library,
        None,
        None,
        access=Access(_config(tmp_path)),
        ledger=ledger,
        roots=[shows],
        trash_dir=trash,
    )
    text = service.drop_upgrade(digest[:6], user_id=7)
    assert old.exists()
    assert retired == []
    assert "Moved old copy" not in text


def test_season_5_episode_upgrade_still_retires_the_matching_episode(tmp_path, monkeypatch):
    shows = tmp_path / "Shows"
    old = shows / "Doctor Who (2005)" / "Season 05" / "Doctor Who - S05E03.avi"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"sd")
    new = shows / "Doctor Who (2005)" / "Season 05" / "Doctor.Who.2005.S05E03.1080p.mkv"
    new.parent.mkdir(parents=True, exist_ok=True)
    new.write_bytes(b"hd")
    trash = tmp_path / "trash"
    trash.mkdir()
    digest = "c2" * 20
    ledger = Ledger(tmp_path / "imports.json")
    ledger.remember(
        digest,
        Label("show", "Doctor Who", 2005, season=5, episode=3),
        replace_path=str(old),
        replace_height=480,
    )
    ledger.mark(
        digest,
        status="imported",
        dest=str(new.parent),
        new_paths=[str(new)],
        upgrade_status="pending",
        new_height=1080,
    )
    library = Library(None, [shows])
    library.loaded = True
    library.copies = [
        Copy(
            "episode", "The Hungry Earth (1)", 2005, "Doctor Who",
            5, 3, 480, str(old),
        ),
    ]
    assert replace_path_confirms_series(
        2005, str(old), library=library, title="Doctor Who", season=5, episode=3,
    ) is True

    def fake_recycle(path):
        target = trash / path.name
        path.replace(target)

    monkeypatch.setattr("plex_queue.upgrades._send_to_recycle_bin", fake_recycle)
    service = Service(
        library,
        None,
        None,
        access=Access(_config(tmp_path)),
        ledger=ledger,
        roots=[shows],
        trash_dir=trash,
    )
    text = service.drop_upgrade(digest[:6], user_id=7)
    assert "Moved old copy" in text
    assert not old.exists()
    assert ledger.state(digest)["upgrade_status"] == "trashed"


def test_season_pack_upgrade_still_confirms_an_episode_from_that_season(tmp_path):
    shows = tmp_path / "Shows"
    old = shows / "Doctor Who (2005)" / "Season 05" / "Doctor Who - S05E08.avi"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"sd")
    library = Library(None, [shows])
    library.loaded = True
    library.copies = [
        Copy(
            "episode", "The Hungry Earth (1)", 2005, "Doctor Who",
            5, 8, 352, str(old),
        ),
    ]
    assert replace_path_confirms_series(
        2005, str(old), library=library, title="Doctor Who", season=5, episode=None,
    ) is True
    other = shows / "Doctor Who (2005)" / "Season 06" / "Doctor Who - S06E08.avi"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"sd")
    library.copies.append(
        Copy(
            "episode", "Let's Kill Hitler", 2005, "Doctor Who",
            6, 8, 352, str(other),
        ),
    )
    assert replace_path_confirms_series(
        2005, str(other), library=library, title="Doctor Who", season=5, episode=None,
    ) is False
