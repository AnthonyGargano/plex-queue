from __future__ import annotations

import logging
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

from deluge_client import DelugeRPCClient

from plex_queue.config import Config
from plex_queue.models import Torrent, pick_for_removal
from plex_queue.place import is_complete, parse_finished
from plex_queue.sshutil import adopt_pinned_address, host_pinned, ssh_options
from plex_queue.vm import DelugeError, GuestAddress, ensure_running

log = logging.getLogger(__name__)


class Deluge:
    def __init__(self, config: Config, address: GuestAddress | None = None):
        self.config = config
        self.address = address or GuestAddress(config.ssh_host)
        self._process: subprocess.Popen | None = None
        self._client: DelugeRPCClient | None = None
        self._lock = threading.Lock()
        self._tunnel_lock = threading.Lock()
        self._tunnel_host = ""
        self.boot_note = ""

    def close(self) -> None:
        if self._process and self._process.poll() is None:
            self._process.terminate()
        self._process = None
        self._client = None

    def list_torrents(self) -> list[Torrent]:
        status = self._call(
            "core.get_torrents_status",
            {},
            [
                "name",
                "state",
                "progress",
                "eta",
                "download_payload_rate",
                "hash",
                "time_added",
            ],
        )
        torrents = []
        for info_hash, fields in status.items():
            torrents.append(
                Torrent(
                    hash=_text(info_hash).lower(),
                    name=_text(fields.get("name") or fields.get(b"name")),
                    state=_text(fields.get("state") or fields.get(b"state")),
                    progress=float(fields.get("progress") or fields.get(b"progress") or 0),
                    eta=int(fields.get("eta") or fields.get(b"eta") or 0),
                    rate=int(
                        fields.get("download_payload_rate")
                        or fields.get(b"download_payload_rate")
                        or 0
                    ),
                    time_added=int(
                        fields.get("time_added") or fields.get(b"time_added") or 0
                    ),
                )
            )
        torrents.sort(key=lambda item: item.name.lower())
        return torrents

    def add_magnet(self, magnet: str) -> None:
        options = {}
        if self.config.deluge_download_location:
            options["download_location"] = self.config.deluge_download_location
        self._call("core.add_torrent_magnet", magnet, options)

    def snapshot(self):
        # Light pass for every torrent, then pull file lists only for finished ones.
        light = self._call(
            "core.get_torrents_status",
            {},
            ["name", "state", "progress", "save_path", "hash"],
        )
        hashes: set[str] = set()
        finished_ids: list[str] = []
        for info_hash, fields in light.items():
            if not isinstance(fields, dict):
                continue
            digest = _text(fields.get("hash") or fields.get(b"hash") or info_hash).lower()
            hashes.add(digest)
            state = _text(fields.get("state") or fields.get(b"state"))
            progress = float(fields.get("progress") or fields.get(b"progress") or 0)
            if is_complete(state, progress):
                finished_ids.append(digest)
        if not finished_ids:
            return [], hashes
        rich = self._call(
            "core.get_torrents_status",
            {"id": finished_ids},
            ["name", "state", "progress", "save_path", "hash", "files"],
        )
        finished, _ = parse_finished(rich)
        return finished, hashes

    def remove_hash(self, info_hash: str) -> None:
        self._call("core.remove_torrent", info_hash.lower(), True)

    def remove(self, needle: str, delete_files: bool) -> str:
        torrents = self.list_torrents()
        chosen, error = pick_for_removal(torrents, needle)
        if error or chosen is None:
            return error or "Nothing in Deluge matches that."
        self._call("core.remove_torrent", chosen.hash, delete_files)
        kept = "Deleted the files." if delete_files else "Left the files on disk."
        return f"Removed {chosen.name}. {kept}"

    def ensure_tunnel(self) -> None:
        """Ensure SSH local forwards (Deluge + optional Torznab) are up."""
        with self._tunnel_lock:
            self._ensure_tunnel()

    def _connect(self) -> None:
        with self._tunnel_lock:
            self._ensure_tunnel()
        client = DelugeRPCClient(
            "127.0.0.1",
            self.config.ssh_local_port,
            self.config.deluge_username,
            self.config.deluge_password,
            decode_utf8=True,
        )
        client.connect()
        self._client = client

    def _call(self, method: str, *args):
        with self._lock:
            if self._client is None:
                self._connect()
            assert self._client is not None
            try:
                return self._client.call(method, *args)
            except Exception:
                log.warning("deluge call failed, reconnecting", exc_info=True)
                self._client = None
                self._connect()
                assert self._client is not None
                return self._client.call(method, *args)

    def _forwards_ready(self) -> bool:
        if not _port_open(self.config.ssh_local_port):
            return False
        torznab = self.config.torznab
        if torznab is not None and not _port_open(torznab.local_port):
            return False
        return True

    def _ensure_tunnel(self) -> None:
        status = ensure_running(
            self.config.vm_name,
            self.address.current or self.address.configured,
            address=self.address,
        )
        if status == "started":
            self.boot_note = f"Started {self.config.vm_name}."
        host = self.address.current
        if not host_pinned(host, self.config.ssh_known_hosts):
            if not adopt_pinned_address(host, self.config.ssh_known_hosts):
                raise DelugeError(
                    "The VM address changed, and its SSH host key does not match the pinned key."
                )
            from plex_queue.securefs import protect_file

            protect_file(self.config.ssh_known_hosts)
        if (
            self._process
            and self._process.poll() is None
            and self._forwards_ready()
            and self._tunnel_host == host
        ):
            return
        if self._process and self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                log.debug("deluge_remote.Deluge._ensure_tunnel: handled subprocess.TimeoutExpired", exc_info=True)
                self._process.kill()
        key = self.config.ssh_key
        if not key.exists():
            raise DelugeError(
                f"SSH key not found at {key}. Run scripts\\setup.ps1, then install the key on the VM."
            )
        ssh = shutil.which("ssh") or r"C:\Windows\System32\OpenSSH\ssh.exe"
        if not Path(ssh).exists():
            raise DelugeError("OpenSSH client is not installed on Windows.")
        command = [
            ssh, "-N",
            "-i", str(key),
            *ssh_options(self.config.ssh_known_hosts),
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            "-L",
            f"127.0.0.1:{self.config.ssh_local_port}:127.0.0.1:{self.config.ssh_remote_port}",
        ]
        torznab = self.config.torznab
        if torznab is not None:
            command.extend(
                [
                    "-L",
                    f"127.0.0.1:{torznab.local_port}:127.0.0.1:{torznab.remote_port}",
                ]
            )
        command.append(f"{self.config.ssh_user}@{host}")
        log.info("opening SSH tunnel to %s", host)
        self._tunnel_host = ""
        # DEVNULL for stderr: a PIPE without a reader can fill and hang ssh -N.
        # Failed starts still show up via poll() + missing local port.
        from plex_queue.winproc import popen

        self._process = popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 15
        while time.time() < deadline:
            if self._process.poll() is not None:
                raise DelugeError(
                    "SSH to the VM failed. Install the plex-queue key for ttt, then try again."
                )
            if self._forwards_ready():
                self._tunnel_host = host
                return
            time.sleep(0.2)
        if self._process.poll() is None:
            self._process.terminate()
        raise DelugeError("SSH tunnel to Deluge did not open.")


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        log.debug("deluge_remote._port_open: handled OSError", exc_info=True)
        return False


def _text(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value or "")
