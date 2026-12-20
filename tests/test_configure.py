from pathlib import Path

import pytest
import yaml

from plex_queue.configure import (
    _confirm_and_pin,
    _download_block_usable,
    _partial_download_config,
    _upsert_top_level_block,
    configure_cli,
    setup_cli,
)
from plex_queue.config import load_config


def test_upsert_download_block_preserves_other_keys():
    original = "telegram:\n  token: keep-me\nvm:\n  name: UbuntuClean\n"
    updated = _upsert_top_level_block(
        original,
        "download",
        {"mode": "ssh", "name": "xtern", "host": "100.68.195.34"},
    )
    assert "token: keep-me" in updated
    assert "name: UbuntuClean" in updated
    assert "mode: ssh" in updated
    again = _upsert_top_level_block(
        updated,
        "download",
        {"mode": "local", "name": "this PC", "download_location": "D:/inbox"},
    )
    assert again.count("download:") == 1
    assert "mode: local" in again
    assert "mode: ssh" not in again


def test_configure_show_reads_legacy_config(tmp_path, capsys):
    path = tmp_path / "config.yaml"
    key = str(tmp_path / "k").replace("\\", "/")
    path.write_text(
        "telegram:\n  token: x\n  setup_secret: secret-secret-16\n"
        "deluge:\n  password: x\n  ssh:\n"
        f"    host: 172.30.161.89\n    user: ttt\n    key_path: '{key}'\n"
        "library:\n  roots: []\n"
        "search:\n  endpoint: https://apibay.org/q.php\n"
        "vm:\n  name: UbuntuClean\n",
        encoding="utf-8",
    )
    configure_cli(path, ["show"])
    out = capsys.readouterr().out
    assert "hyperv" in out
    assert "UbuntuClean" in out


def test_configure_download_writes_ssh_block(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    key = str(tmp_path / "k").replace("\\", "/")
    path.write_text(
        yaml.safe_dump(
            {
                "telegram": {"token": "x", "setup_secret": "secret-secret-16"},
                "deluge": {
                    "password": "keep-secret",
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
    configure_cli(
        path,
        [
            "download",
            "--mode", "ssh",
            "--name", "xtern",
            "--host", "100.68.195.34",
            "--user", "ttt",
            "--key-path", key,
        ],
    )
    text = path.read_text(encoding="utf-8")
    assert "keep-secret" in text
    assert (tmp_path / "data" / "config.yaml.bak").exists()
    assert not path.with_suffix(".yaml.bak").exists()
    cfg = load_config(path)
    assert cfg.download_mode == "ssh"
    assert cfg.ssh_host == "100.68.195.34"
    assert cfg.deluge_password == "keep-secret"
    assert cfg.deluge_download_location.replace("\\", "/").startswith("/")
    assert not (tmp_path / "config.configure-tmp.yaml").exists()
    assert not (tmp_path / "config.yaml.tmp").exists()
    assert not (tmp_path / "data" / "config.yaml.tmp").exists()


def _invalid_config_with_env_library(tmp_path: Path, monkeypatch) -> Path:
    movies = tmp_path / "Movies"
    movies.mkdir()
    monkeypatch.setenv("PQ_LIB_ROOT", str(movies))
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "telegram": {"token": "x", "setup_secret": "short"},
                "deluge": {
                    "password": "x",
                    "ssh": {
                        "host": "172.30.161.89",
                        "user": "ttt",
                        "key_path": str(tmp_path / "k"),
                    },
                },
                "library": {"roots": ["%PQ_LIB_ROOT%"]},
                "search": {"endpoint": "https://example.test/q.php"},
                "vm": {"name": "UbuntuClean"},
                "download": {
                    "mode": "local",
                    "download_location": str(movies / "inbox"),
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def test_partial_config_expands_known_hosts(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    monkeypatch.setenv("PQ_KNOWN_HOSTS", str(tmp_path / "pinned_hosts"))
    path.write_text(
        yaml.safe_dump(
            {
                "telegram": {"token": "x", "setup_secret": "short"},
                "deluge": {
                    "password": "x",
                    "ssh": {
                        "host": "172.30.161.89",
                        "user": "ttt",
                        "key_path": str(tmp_path / "k"),
                        "known_hosts": "%PQ_KNOWN_HOSTS%",
                    },
                },
                "library": {"roots": []},
                "search": {"endpoint": "https://example.test/q.php"},
                "vm": {"name": "UbuntuClean"},
            }
        ),
        encoding="utf-8",
    )
    current = _partial_download_config(path)
    assert current.ssh_known_hosts == tmp_path / "pinned_hosts"


def test_partial_config_expands_env_library_roots(tmp_path, monkeypatch):
    path = _invalid_config_with_env_library(tmp_path, monkeypatch)
    current = _partial_download_config(path)
    assert current.roots[0] == tmp_path / "Movies"
    assert _download_block_usable(path) is False


def test_configure_keeps_download_block_when_other_settings_fail(tmp_path, monkeypatch, capsys):
    path = tmp_path / "config.yaml"
    key = str(tmp_path / "k").replace("\\", "/")
    path.write_text(
        yaml.safe_dump(
            {
                "telegram": {"token": "x", "setup_secret": "secret-secret-16"},
                "deluge": {
                    "password": "keep-secret",
                    "ssh": {"host": "172.30.161.89", "user": "ttt", "key_path": key},
                },
                "library": {"roots": []},
                "search": {"endpoint": "http://example.test/q.php"},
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
    configure_cli(
        path,
        [
            "download",
            "--mode", "ssh",
            "--name", "xtern",
            "--host", "100.68.195.34",
            "--user", "ttt",
            "--key-path", key,
        ],
    )
    text = path.read_text(encoding="utf-8")
    assert "100.68.195.34" in text
    assert "Download settings were saved" in capsys.readouterr().out


def test_configure_local_rejects_env_library_root_when_config_invalid(tmp_path, monkeypatch):
    path = _invalid_config_with_env_library(tmp_path, monkeypatch)
    inbox = tmp_path / "Movies" / "inbox"
    with pytest.raises(SystemExit, match="library roots"):
        configure_cli(
            path,
            [
                "download",
                "--mode", "local",
                "--name", "this PC",
                "--download-location", str(inbox),
            ],
        )


def test_setup_accepts_download_flags(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    key = str(tmp_path / "k").replace("\\", "/")
    path.write_text(
        yaml.safe_dump(
            {
                "telegram": {"token": "x", "setup_secret": "secret-secret-16"},
                "deluge": {
                    "password": "keep-secret",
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
        "plex_queue.configure._probe_keys_and_fingerprints",
        lambda *_args, **_kwargs: (
            ["100.68.195.34 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFake"],
            ["100.68.195.34 SHA256:MISL7Scqse07HXN1Rv+P78ArVxA2P1LmL/W6Q8OUdn4"],
        ),
    )
    monkeypatch.setattr(
        "plex_queue.configure.host_fingerprints",
        lambda *_args, **_kwargs: [
            "256 SHA256:MISL7Scqse07HXN1Rv+P78ArVxA2P1LmL/W6Q8OUdn4 100.68.195.34 (ED25519)"
        ],
    )
    setup_cli(
        path,
        [
            "--mode", "ssh",
            "--name", "xtern",
            "--host", "100.68.195.34",
            "--user", "ttt",
            "--key-path", key,
        ],
    )
    cfg = load_config(path)
    assert cfg.ssh_host == "100.68.195.34"


def test_pinned_key_matches_requires_every_fingerprint(tmp_path, monkeypatch):
    from plex_queue.configure import _pinned_key_matches

    known = tmp_path / "known_hosts"
    known.write_text("100.68.195.34 ssh-ed25519 AAAAone\n", encoding="utf-8")
    monkeypatch.setattr(
        "plex_queue.configure.host_fingerprints",
        lambda *_args, **_kwargs: [
            "256 SHA256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa 100.68.195.34 (ED25519)",
            "3072 SHA256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb 100.68.195.34 (RSA)",
        ],
    )
    assert not _pinned_key_matches(
        "100.68.195.34",
        known,
        ["256 SHA256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa 100.68.195.34 (ED25519)"],
    )
    assert _pinned_key_matches(
        "100.68.195.34",
        known,
        [
            "256 SHA256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa 100.68.195.34 (ED25519)",
            "3072 SHA256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb 100.68.195.34 (RSA)",
        ],
    )


def test_confirm_and_pin_keeps_existing_pin_when_host_is_offline(tmp_path, monkeypatch, capsys):
    known = tmp_path / "known_hosts"
    known.write_text("100.68.195.34 ssh-ed25519 AAAAkept\n", encoding="utf-8")
    monkeypatch.setattr("plex_queue.configure.host_pinned", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        "plex_queue.configure.host_fingerprints",
        lambda *_args, **_kwargs: [
            "256 SHA256:MISL7Scqse07HXN1Rv+P78ArVxA2P1LmL/W6Q8OUdn4 100.68.195.34 (ED25519)"
        ],
    )
    monkeypatch.setattr(
        "plex_queue.configure._probe_keys_and_fingerprints",
        lambda *_args, **_kwargs: ([], []),
    )
    _confirm_and_pin(
        "100.68.195.34",
        known,
        fingerprint="",
        assume_yes=False,
    )
    assert "AAAAkept" in known.read_text(encoding="utf-8")
    assert "existing pin was kept" in capsys.readouterr().out


def test_confirm_and_pin_writes_only_the_confirmed_key(tmp_path, monkeypatch):
    known = tmp_path / "known_hosts"
    monkeypatch.setattr(
        "plex_queue.configure._probe_keys_and_fingerprints",
        lambda *_args, **_kwargs: (
            [
                "100.68.195.34 ssh-ed25519 AAAAconfirmed",
                "100.68.195.34 ssh-rsa AAAAother",
            ],
            [
                "ssh-ed25519 SHA256:MISL7Scqse07HXN1Rv+P78ArVxA2P1LmL/W6Q8OUdn4 100.68.195.34",
                "ssh-rsa SHA256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb 100.68.195.34",
            ],
        ),
    )
    monkeypatch.setattr("plex_queue.configure.protect_file", lambda *_args, **_kwargs: None)
    _confirm_and_pin(
        "100.68.195.34",
        known,
        fingerprint="SHA256:MISL7Scqse07HXN1Rv+P78ArVxA2P1LmL/W6Q8OUdn4",
        assume_yes=False,
    )
    text = known.read_text(encoding="utf-8")
    assert "AAAAconfirmed" in text
    assert "AAAAother" not in text


def test_confirm_and_pin_replaces_changed_host_key(tmp_path, monkeypatch):
    known = tmp_path / "known_hosts"
    known.write_text(
        "100.68.195.34 ssh-ed25519 AAAAold\n"
        "192.168.50.133 ssh-ed25519 AAAAold\n"
        "172.30.161.89 ssh-ed25519 AAAAprevioushost\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("plex_queue.configure.host_pinned", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        "plex_queue.configure.host_fingerprints",
        lambda *_args, **_kwargs: [
            "256 SHA256:oldfingerprintvalue000000000000000 100.68.195.34 (ED25519)"
        ],
    )
    monkeypatch.setattr(
        "plex_queue.configure._probe_keys_and_fingerprints",
        lambda *_args, **_kwargs: (
            ["100.68.195.34 ssh-ed25519 AAAAnew"],
            ["100.68.195.34 SHA256:MISL7Scqse07HXN1Rv+P78ArVxA2P1LmL/W6Q8OUdn4"],
        ),
    )
    _confirm_and_pin(
        "100.68.195.34",
        known,
        fingerprint="SHA256:MISL7Scqse07HXN1Rv+P78ArVxA2P1LmL/W6Q8OUdn4",
        assume_yes=False,
    )
    text = known.read_text(encoding="utf-8")
    assert "AAAAnew" in text
    assert "AAAAold" not in text
    assert "192.168.50.133" not in text
    assert "AAAAprevioushost" not in text
