import os
from pathlib import Path

import pytest
import yaml

from plex_queue import config as config_mod
from plex_queue.fetch import LocalFetch, TransferError
from plex_queue.host import DownloadHost
from plex_queue.vm import GuestAddress


def _load(tmp_path: Path, payload: dict):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    original = config_mod.validate_search_endpoint

    def _no_resolve(endpoint: str, *, resolve: bool = True) -> str:
        return original(endpoint, resolve=False)

    config_mod.validate_search_endpoint = _no_resolve  # type: ignore[assignment]
    try:
        return config_mod.load_config(path)
    finally:
        config_mod.validate_search_endpoint = original  # type: ignore[assignment]


def _base(tmp_path: Path) -> dict:
    return {
        "telegram": {"token": "x", "setup_secret": "secret-secret-16"},
        "deluge": {
            "password": "x",
            "ssh": {"host": "172.30.161.89", "user": "ttt", "key_path": str(tmp_path / "k")},
        },
        "library": {"roots": []},
        "search": {"endpoint": "https://example.test/q.php"},
        "vm": {"name": "UbuntuClean"},
    }


def test_legacy_localhost_ssh_host_is_rejected(tmp_path):
    payload = _base(tmp_path)
    payload["deluge"]["ssh"]["host"] = "localhost"
    with pytest.raises(SystemExit, match="not allowed"):
        _load(tmp_path, payload)


def test_legacy_vm_config_loads_as_hyperv(tmp_path):
    cfg = _load(tmp_path, _base(tmp_path))
    assert cfg.download_mode == "hyperv"
    assert cfg.host_label == "UbuntuClean"
    assert cfg.ssh_host == "172.30.161.89"
    assert cfg.uses_ssh is True


def test_ssh_download_block_loads_tailscale_host(tmp_path):
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "ssh",
        "name": "xtern",
        "host": "100.68.195.34",
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
    }
    cfg = _load(tmp_path, payload)
    assert cfg.download_mode == "ssh"
    assert cfg.host_label == "xtern"
    assert cfg.ssh_host == "100.68.195.34"


def test_local_mode_requires_download_location(tmp_path):
    payload = _base(tmp_path)
    payload["download"] = {"mode": "local", "name": "this PC"}
    with pytest.raises(SystemExit, match="download_location"):
        _load(tmp_path, payload)


def test_local_mode_does_not_require_ssh_key(tmp_path):
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "local",
        "name": "this PC",
        "download_location": str(tmp_path / "inbox"),
    }
    payload["deluge"]["download_location"] = str(tmp_path / "inbox")
    cfg = _load(tmp_path, payload)
    assert cfg.download_mode == "local"
    assert cfg.uses_ssh is False
    assert config_mod.download_roots(cfg) == (str(tmp_path / "inbox").replace("\\", "/"),)


def test_download_block_without_mode_defaults_to_hyperv(tmp_path):
    payload = _base(tmp_path)
    payload["download"] = {
        "name": "UbuntuClean",
        "host": "172.30.161.89",
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
    }
    cfg = _load(tmp_path, payload)
    assert cfg.download_mode == "hyperv"


def test_invalid_download_mode_is_rejected(tmp_path):
    payload = _base(tmp_path)
    payload["download"] = {"mode": "cloud"}
    with pytest.raises(SystemExit, match="download.mode"):
        _load(tmp_path, payload)


def test_ssh_host_does_not_start_hyperv(tmp_path, monkeypatch):
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "ssh",
        "name": "xtern",
        "host": "100.68.195.34",
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
    }
    cfg = _load(tmp_path, payload)
    host = DownloadHost(cfg, GuestAddress(cfg.ssh_host))

    def boom(*_args, **_kwargs):
        raise AssertionError("Hyper-V should not start for ssh mode")

    monkeypatch.setattr("plex_queue.host.ensure_running", boom)
    monkeypatch.setattr("plex_queue.host.guest_reachable", lambda *_args, **_kwargs: True)
    assert host.ensure_ready() == "running"
    assert host.address.current == "100.68.195.34"
    assert host.reachable() is True


def test_ensure_tunnel_refuses_foreign_local_forwards(monkeypatch):
    from types import SimpleNamespace

    from plex_queue.deluge_remote import Deluge
    from plex_queue.vm import DelugeError

    cfg = SimpleNamespace(
        download_mode="ssh",
        ssh_host="192.168.50.133",
        ssh_local_port=15884,
        ssh_remote_port=58846,
        ssh_known_hosts=Path("known"),
        ssh_key=Path("key"),
        ssh_user="ttt",
        torznab=None,
        host_label="xtern",
        vm_name="",
        uses_ssh=True,
    )
    deluge = Deluge(cfg)
    deluge.address.current = "192.168.50.133"
    monkeypatch.setattr(deluge.host, "ensure_ready", lambda: "running")
    monkeypatch.setattr("plex_queue.deluge_remote.host_pinned", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(deluge, "_any_local_forward_open", lambda: True)
    with pytest.raises(DelugeError, match="already in use"):
        deluge._ensure_tunnel()


def test_ensure_tunnel_refuses_partial_foreign_forward(monkeypatch):
    from types import SimpleNamespace

    from plex_queue.deluge_remote import Deluge
    from plex_queue.vm import DelugeError

    cfg = SimpleNamespace(
        download_mode="ssh",
        ssh_host="192.168.50.133",
        ssh_local_port=15884,
        ssh_remote_port=58846,
        ssh_known_hosts=Path("known"),
        ssh_key=Path("key"),
        ssh_user="ttt",
        torznab=SimpleNamespace(local_port=19696, remote_port=9117),
        host_label="xtern",
        vm_name="",
        uses_ssh=True,
    )
    deluge = Deluge(cfg)
    deluge.address.current = "192.168.50.133"
    monkeypatch.setattr(deluge.host, "ensure_ready", lambda: "running")
    monkeypatch.setattr("plex_queue.deluge_remote.host_pinned", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        "plex_queue.deluge_remote._listen_pids",
        lambda port: {999} if port == 15884 else set(),
    )
    monkeypatch.setattr("plex_queue.deluge_remote._port_open", lambda port: port == 15884)
    with pytest.raises(DelugeError, match="already in use"):
        deluge._ensure_tunnel()


def test_owned_forwards_require_this_ssh_pid(monkeypatch):
    from types import SimpleNamespace

    from plex_queue.deluge_remote import Deluge

    cfg = SimpleNamespace(
        download_mode="ssh",
        ssh_host="192.168.50.133",
        ssh_local_port=15884,
        ssh_remote_port=58846,
        ssh_known_hosts=Path("known"),
        ssh_key=Path("key"),
        ssh_user="ttt",
        torznab=SimpleNamespace(local_port=19696, remote_port=9117),
        host_label="xtern",
        vm_name="",
        uses_ssh=True,
    )
    deluge = Deluge(cfg)
    deluge._process = SimpleNamespace(pid=4242, poll=lambda: None)
    monkeypatch.setattr(
        "plex_queue.deluge_remote._listen_pids",
        lambda port: {1111} if port == 15884 else {4242},
    )
    assert deluge._owned_forwards_ready() is False
    monkeypatch.setattr("plex_queue.deluge_remote._listen_pids", lambda _port: {4242})
    assert deluge._owned_forwards_ready() is True


def test_listen_pids_sees_this_process():
    import socket

    from plex_queue.deluge_remote import _listen_pids

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port = sock.getsockname()[1]
    try:
        owners = _listen_pids(port)
        assert owners is not None
        assert os.getpid() in owners
    finally:
        sock.close()


def test_tailscale_address_can_be_pinned():
    from plex_queue.vm import usable_guest_ipv4

    assert usable_guest_ipv4("100.68.195.34")
    assert not usable_guest_ipv4("127.0.0.1")


def test_mixed_remote_then_loopback_hostname_is_refused(monkeypatch):
    from plex_queue.config import safe_download_connect_ip

    def _mixed(host, port, type=0):
        return [
            (0, 0, 0, "", ("192.168.50.133", port)),
            (0, 0, 0, "", ("127.0.0.1", port)),
        ]

    monkeypatch.setattr(config_mod.socket, "getaddrinfo", _mixed)
    with pytest.raises(ValueError, match="not allowed"):
        safe_download_connect_ip("download-box")


def test_hostname_with_link_local_answer_still_uses_remote_ipv4(monkeypatch):
    from plex_queue.config import download_host_is_this_pc, safe_download_connect_ip

    def _mixed(host, port, type=0):
        return [
            (0, 0, 0, "", ("fe80::133", port, 0, 0)),
            (0, 0, 0, "", ("192.168.50.133", port)),
        ]

    monkeypatch.setattr(config_mod.socket, "getaddrinfo", _mixed)
    assert download_host_is_this_pc("download-box") is False
    assert safe_download_connect_ip("download-box") == "192.168.50.133"


def test_ipv6_only_download_hostname_is_not_used_for_ssh(tmp_path, monkeypatch):
    from plex_queue.config import safe_download_connect_ip

    def _ipv6(host, port, type=0):
        return [(0, 0, 0, "", ("fd00::133", port, 0, 0))]

    monkeypatch.setattr(config_mod.socket, "getaddrinfo", _ipv6)
    with pytest.raises(ValueError, match="did not resolve"):
        safe_download_connect_ip("download-box")


def test_ssh_reachable_is_false_when_hostname_does_not_resolve(tmp_path, monkeypatch):
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "ssh",
        "host": "download-box",
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
    }

    def _private(host, port, type=0):
        return [(0, 0, 0, "", ("192.168.50.133", port))]

    monkeypatch.setattr(config_mod.socket, "getaddrinfo", _private)
    cfg = _load(tmp_path, payload)

    def _fail(host, port, type=0):
        raise OSError("dns down")

    monkeypatch.setattr(config_mod.socket, "getaddrinfo", _fail)
    host = DownloadHost(cfg)
    assert host.reachable() is False


def test_hyperv_unresolved_hostname_still_discovers(tmp_path, monkeypatch):
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "hyperv",
        "name": "UbuntuClean",
        "vm_name": "UbuntuClean",
        "host": "download-box",
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
    }

    def _private(host, port, type=0):
        return [(0, 0, 0, "", ("172.30.161.89", port))]

    monkeypatch.setattr(config_mod.socket, "getaddrinfo", _private)
    cfg = _load(tmp_path, payload)

    def _fail(host, port, type=0):
        raise OSError("dns down")

    monkeypatch.setattr(config_mod.socket, "getaddrinfo", _fail)
    seen = {}

    def _running(name, host, address=None, **_kwargs):
        seen["host"] = host
        if address is not None:
            address.current = "172.30.161.89"
        return "running"

    monkeypatch.setattr("plex_queue.host.ensure_running", _running)
    host = DownloadHost(cfg)
    assert host.ensure_ready() == "running"
    assert seen["host"] == ""
    assert host.address.current == "172.30.161.89"


def test_local_mode_rejects_posix_download_location_on_windows(tmp_path):
    if os.name != "nt":
        pytest.skip("Windows local folders use drive letters")
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "local",
        "download_location": "/home/ttt/Downloads",
    }
    with pytest.raises(SystemExit, match="Windows folder"):
        _load(tmp_path, payload)


def test_local_download_location_is_canonicalized(tmp_path):
    inbox = tmp_path / "inbox"
    nested = inbox / "downloads"
    nested.mkdir(parents=True)
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "local",
        "download_location": str(inbox / "." / "downloads"),
    }
    cfg = _load(tmp_path, payload)
    assert Path(cfg.deluge_download_location) == nested.resolve()
    assert "." not in Path(cfg.deluge_download_location).parts


def test_ssh_mode_rejects_parent_segments_in_download_location(tmp_path):
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "ssh",
        "host": "100.68.195.34",
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
        "download_location": "/home/ttt/Downloads/../secret",
    }
    with pytest.raises(SystemExit, match="POSIX path"):
        _load(tmp_path, payload)


def test_ssh_mode_rejects_windows_download_location(tmp_path):
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "ssh",
        "host": "100.68.195.34",
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
        "download_location": r"D:\inbox",
    }
    with pytest.raises(SystemExit, match="POSIX path"):
        _load(tmp_path, payload)


def test_local_fetch_copies_a_confined_file(tmp_path):
    root = tmp_path / "inbox"
    root.mkdir()
    source = root / "movie.mkv"
    payload = b"hello\x1a\r\nworld"
    source.write_bytes(payload)
    dest = tmp_path / "out" / "movie.mkv"
    LocalFetch((str(root),)).fetch(str(source), dest, len(payload))
    assert dest.read_bytes() == payload


def test_local_fetch_reads_file_held_open_for_write(tmp_path):
    root = tmp_path / "inbox"
    root.mkdir()
    source = root / "movie.mkv"
    payload = b"seeded-bytes"
    source.write_bytes(payload)
    dest = tmp_path / "out" / "movie.mkv"
    with source.open("r+b"):
        LocalFetch((str(root),)).fetch(str(source), dest, len(payload))
    assert dest.read_bytes() == payload


def test_local_fetch_refuses_path_outside_root(tmp_path):
    root = tmp_path / "inbox"
    root.mkdir()
    outsider = tmp_path / "secret.mkv"
    outsider.write_bytes(b"nope")
    dest = tmp_path / "out" / "secret.mkv"
    with pytest.raises(TransferError, match="leaves the download folder"):
        LocalFetch((str(root),)).fetch(str(outsider), dest, 4)
    assert not dest.exists()


def test_windows_download_folder_is_accepted_for_local_mode():
    from plex_queue.place import remote_join, safe_save_path

    assert safe_save_path(r"D:\Downloads\Movie", (r"D:\Downloads",)) == "D:/Downloads/Movie"
    assert remote_join(r"D:\Downloads", "Movie/file.mkv", (r"D:\Downloads",)) == (
        "D:/Downloads/Movie/file.mkv"
    )
    assert safe_save_path(r"D:\Downloads\..\Windows", (r"D:\Downloads",)) is None
    folded = safe_save_path(r"D:\downloads\Movie", (r"D:\Downloads",))
    assert folded is not None
    assert folded.replace("\\", "/").casefold() == "d:/downloads/movie"


def test_safe_save_path_accepts_subst_alias(monkeypatch):
    from pathlib import Path

    from plex_queue.place import safe_save_path

    def _final(path: Path) -> Path:
        text = str(path).replace("\\", "/")
        if text.casefold().startswith("m:/downloads"):
            return Path("D:/Downloads" + text[len("M:/Downloads") :])
        return Path(text)

    monkeypatch.setattr("plex_queue.sidecars.final_path", _final)
    assert safe_save_path(r"M:\Downloads\Movie", (r"D:\Downloads",)) == "D:/Downloads/Movie"
    assert safe_save_path(r"M:\Other\Movie", (r"D:\Downloads",)) is None


def test_example_placeholder_host_can_load_for_setup(tmp_path):
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "hyperv",
        "name": "UbuntuClean",
        "host": "PUT_VM_SSH_HOST_HERE",
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
    }
    payload["deluge"]["ssh"]["host"] = "PUT_VM_SSH_HOST_HERE"
    cfg = _load(tmp_path, payload)
    assert cfg.ssh_host == "PUT_VM_SSH_HOST_HERE"


def test_placeholder_download_host_falls_back_to_legacy_ssh(tmp_path):
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "hyperv",
        "name": "UbuntuClean",
        "host": "PUT_VM_SSH_HOST_HERE",
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
    }
    cfg = _load(tmp_path, payload)
    assert cfg.ssh_host == "172.30.161.89"


def test_configure_cli_accepts_mode_flags(tmp_path, monkeypatch):
    from plex_queue.__main__ import main

    path = tmp_path / "config.yaml"
    key = str(tmp_path / "k").replace("\\", "/")
    path.write_text(
        yaml.safe_dump(
            {
                "telegram": {"token": "x", "setup_secret": "secret-secret-16"},
                "deluge": {
                    "password": "x",
                    "ssh": {"host": "172.30.161.89", "user": "ttt", "key_path": key},
                },
                "library": {"roots": []},
                "search": {"endpoint": "https://apibay.org/q.php"},
                "vm": {"name": "UbuntuClean"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("plex_queue.configure.host_pinned", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        "plex_queue.configure.host_fingerprints",
        lambda *_args, **_kwargs: ["SHA256:MISL7Scqse07HXN1Rv+P78ArVxA2P1LmL/W6Q8OUdn4"],
    )
    monkeypatch.setattr(
        "plex_queue.configure._probe_keys_and_fingerprints",
        lambda *_args, **_kwargs: (
            ["100.68.195.34 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFake"],
            ["SHA256:MISL7Scqse07HXN1Rv+P78ArVxA2P1LmL/W6Q8OUdn4"],
        ),
    )
    main(
        [
            "configure",
            "download",
            "--mode", "ssh",
            "--name", "xtern",
            "--host", "100.68.195.34",
            "--user", "ttt",
            "--key-path", key,
            "--config", str(path),
        ]
    )
    cfg = _load(tmp_path, yaml.safe_load(path.read_text(encoding="utf-8")))
    assert cfg.download_mode == "ssh"
    assert cfg.ssh_host == "100.68.195.34"


def test_local_unc_download_folder_is_rejected(tmp_path):
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "local",
        "download_location": r"\\nas\downloads",
    }
    with pytest.raises(SystemExit, match="network path"):
        _load(tmp_path, payload)


def test_localhost_download_host_is_rejected(tmp_path):
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "ssh",
        "host": "localhost",
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
    }
    with pytest.raises(SystemExit, match="not allowed"):
        _load(tmp_path, payload)


@pytest.mark.parametrize(
    "host",
    ["localhost.", "localhost.localdomain.", "127.0.0.1.", "127.1", "2130706433"],
)
def test_trailing_dot_loopback_download_host_is_rejected(tmp_path, host):
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "ssh",
        "host": host,
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
    }
    with pytest.raises(SystemExit, match="not allowed"):
        _load(tmp_path, payload)


def test_download_host_resolving_to_loopback_is_rejected(tmp_path, monkeypatch):
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "ssh",
        "host": "download-box",
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
    }

    def _loopback(host, port, type=0):
        return [(0, 0, 0, "", ("127.0.0.1", port))]

    monkeypatch.setattr(config_mod.socket, "getaddrinfo", _loopback)
    with pytest.raises(SystemExit, match="not allowed"):
        _load(tmp_path, payload)


def test_download_host_resolving_to_mapped_loopback_is_rejected(tmp_path, monkeypatch):
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "ssh",
        "host": "download-box",
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
    }

    def _mapped(host, port, type=0):
        return [(0, 0, 0, "", ("::ffff:127.0.0.1", port, 0, 0))]

    monkeypatch.setattr(config_mod.socket, "getaddrinfo", _mapped)
    with pytest.raises(SystemExit, match="not allowed"):
        _load(tmp_path, payload)


def test_ssh_host_refuses_connect_when_name_resolves_to_loopback(tmp_path, monkeypatch):
    from plex_queue.host import DownloadHost
    from plex_queue.vm import DelugeError

    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "ssh",
        "host": "download-box",
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
    }

    def _private(host, port, type=0):
        return [(0, 0, 0, "", ("192.168.50.133", port))]

    monkeypatch.setattr(config_mod.socket, "getaddrinfo", _private)
    cfg = _load(tmp_path, payload)

    def _loopback(host, port, type=0):
        return [(0, 0, 0, "", ("127.0.0.1", port))]

    monkeypatch.setattr(config_mod.socket, "getaddrinfo", _loopback)
    host = DownloadHost(cfg)
    assert host.reachable() is False
    with pytest.raises(DelugeError, match="this PC"):
        host.ensure_ready()


def test_hyperv_host_refuses_connect_when_name_resolves_to_loopback(tmp_path, monkeypatch):
    from plex_queue.vm import DelugeError

    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "hyperv",
        "name": "UbuntuClean",
        "vm_name": "UbuntuClean",
        "host": "download-box",
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
    }

    def _private(host, port, type=0):
        return [(0, 0, 0, "", ("172.30.161.89", port))]

    monkeypatch.setattr(config_mod.socket, "getaddrinfo", _private)
    cfg = _load(tmp_path, payload)

    def _loopback(host, port, type=0):
        return [(0, 0, 0, "", ("127.0.0.1", port))]

    monkeypatch.setattr(config_mod.socket, "getaddrinfo", _loopback)
    monkeypatch.setattr(
        "plex_queue.host.ensure_running",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("Hyper-V must not start")),
    )
    host = DownloadHost(cfg)
    assert host.reachable() is False
    with pytest.raises(DelugeError, match="this PC"):
        host.ensure_ready()


def test_download_host_on_this_pc_lan_address_is_rejected(tmp_path, monkeypatch):
    payload = _base(tmp_path)
    payload["download"] = {
        "mode": "ssh",
        "host": "192.168.50.143",
        "user": "ttt",
        "key_path": str(tmp_path / "k"),
    }
    monkeypatch.setattr(config_mod, "_this_pc_addresses", lambda: {"192.168.50.143"})
    with pytest.raises(SystemExit, match="not allowed"):
        _load(tmp_path, payload)


def test_local_delete_allows_empty_file_list_inside_download_folder(tmp_path):
    from plex_queue.deluge_remote import local_torrent_files_safe_to_delete

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    assert local_torrent_files_safe_to_delete(str(inbox), [], str(inbox))
    nested = inbox / "Movie"
    nested.mkdir()
    library = tmp_path / "Movies"
    library.mkdir()
    try:
        (nested / "link").symlink_to(library, target_is_directory=True)
    except OSError:
        pytest.skip("directory links are not available")
    assert not local_torrent_files_safe_to_delete(str(nested), [], str(inbox))


def test_local_download_folder_cannot_overlap_import_shelf(tmp_path):
    payload = _base(tmp_path)
    shelf = tmp_path / "ImportMovies"
    shelf.mkdir()
    payload["library"]["roots"] = [str(tmp_path / "Library")]
    payload["import"] = {"movies": [str(shelf)]}
    payload["download"] = {
        "mode": "local",
        "download_location": str(shelf / "inbox"),
    }
    with pytest.raises(SystemExit, match="library roots"):
        _load(tmp_path, payload)


def test_local_download_folder_cannot_overlap_library(tmp_path):
    payload = _base(tmp_path)
    library = tmp_path / "Movies"
    library.mkdir()
    payload["library"]["roots"] = [str(library)]
    payload["download"] = {
        "mode": "local",
        "download_location": str(library / "inbox"),
    }
    payload["deluge"]["download_location"] = str(library / "inbox")
    with pytest.raises(SystemExit, match="library roots"):
        _load(tmp_path, payload)


def test_fingerprint_match_rejects_empty_and_substrings():
    from plex_queue.configure import _fingerprint_matches

    probed = ["ssh-ed25519 SHA256:MISL7Scqse07HXN1Rv+P78ArVxA2P1LmL/W6Q8OUdn4 100.68.195.34"]
    assert _fingerprint_matches("SHA256:MISL7Scqse07HXN1Rv+P78ArVxA2P1LmL/W6Q8OUdn4", probed)
    assert not _fingerprint_matches("", probed)
    assert not _fingerprint_matches("SHA256", probed)
    assert not _fingerprint_matches("SHA256:", probed)
    assert _fingerprint_matches(
        "256 SHA256:MISL7Scqse07HXN1Rv+P78ArVxA2P1LmL/W6Q8OUdn4 (ED25519)",
        probed,
    )


def test_local_delete_refuses_outside_and_library_paths(tmp_path):
    from plex_queue.deluge_remote import local_save_path_safe_to_delete

    inbox = tmp_path / "inbox"
    movie = inbox / "Movie"
    library = tmp_path / "Movies"
    movie.mkdir(parents=True)
    library.mkdir()
    assert local_save_path_safe_to_delete(str(movie), str(inbox), (library,))
    assert not local_save_path_safe_to_delete(str(library), str(inbox), (library,))
    assert not local_save_path_safe_to_delete(str(tmp_path / "other"), str(inbox), (library,))


def test_local_delete_refuses_nested_directory_link(tmp_path):
    from plex_queue.deluge_remote import local_torrent_files_safe_to_delete

    inbox = tmp_path / "inbox"
    movie = inbox / "Movie"
    library = tmp_path / "Movies"
    nested = movie / "Season 01"
    target = library / "escaped"
    nested.mkdir(parents=True)
    target.mkdir(parents=True)
    (target / "episode.mkv").write_bytes(b"x")
    link = nested / "link"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        created = False
        if hasattr(link, "is_junction"):
            try:
                import _winapi

                _winapi.CreateJunction(str(target), str(link))
                created = True
            except (AttributeError, OSError):
                created = False
        if not created:
            pytest.skip("directory links are not available")
    assert not local_torrent_files_safe_to_delete(
        str(movie),
        ["Season 01/link/episode.mkv"],
        str(inbox),
    )


def test_local_delete_ignores_unrelated_sibling_link(tmp_path):
    from plex_queue.deluge_remote import local_torrent_files_safe_to_delete

    inbox = tmp_path / "inbox"
    movie = inbox / "Movie"
    other = inbox / "Other"
    library = tmp_path / "Movies"
    movie.mkdir(parents=True)
    other.mkdir()
    library.mkdir()
    (movie / "film.mkv").write_bytes(b"x")
    try:
        (other / "link").symlink_to(library, target_is_directory=True)
    except OSError:
        pytest.skip("directory links are not available")
    assert local_torrent_files_safe_to_delete(str(inbox), ["Movie/film.mkv"], str(inbox))


def test_configure_repairs_invalid_download_host(tmp_path, monkeypatch):
    from plex_queue.configure import configure_cli

    path = tmp_path / "config.yaml"
    key = str(tmp_path / "k").replace("\\", "/")
    path.write_text(
        yaml.safe_dump(
            {
                "telegram": {"token": "x", "setup_secret": "secret-secret-16"},
                "download": {
                    "mode": "ssh",
                    "name": "broken",
                    "host": "localhost",
                    "user": "ttt",
                    "key_path": key,
                },
                "deluge": {
                    "password": "keep-secret",
                    "ssh": {"host": "localhost", "user": "ttt", "key_path": key},
                },
                "library": {"roots": []},
                "search": {"endpoint": "https://apibay.org/q.php"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("plex_queue.configure.host_pinned", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        "plex_queue.configure.host_fingerprints",
        lambda *_args, **_kwargs: ["SHA256:MISL7Scqse07HXN1Rv+P78ArVxA2P1LmL/W6Q8OUdn4"],
    )
    monkeypatch.setattr(
        "plex_queue.configure._probe_keys_and_fingerprints",
        lambda *_args, **_kwargs: (
            ["100.68.195.34 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFake"],
            ["SHA256:MISL7Scqse07HXN1Rv+P78ArVxA2P1LmL/W6Q8OUdn4"],
        ),
    )
    configure_cli(
        path,
        [
            "download",
            "--mode", "ssh",
            "--name", "xtern",
            "--host", "100.68.195.34",
            "--user", "ttt",
            "--key-path", key,
            "--download-location", "/home/ttt/Downloads",
        ],
    )
    cfg = _load(tmp_path, yaml.safe_load(path.read_text(encoding="utf-8")))
    assert cfg.ssh_host == "100.68.195.34"
    assert cfg.deluge_download_location.replace("\\", "/").startswith("/")


def test_local_fetch_refuses_symlink(tmp_path):
    root = tmp_path / "inbox"
    root.mkdir()
    target = root / "real.mkv"
    target.write_bytes(b"hello")
    link = root / "link.mkv"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks are not available")
    dest = tmp_path / "out" / "link.mkv"
    with pytest.raises(TransferError, match="symlink"):
        LocalFetch((str(root),)).fetch(str(link), dest, 5)
