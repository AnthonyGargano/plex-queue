from __future__ import annotations

import logging
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

from deluge_client import DelugeRPCClient

from plex_queue.config import Config
from plex_queue.host import DownloadHost
from plex_queue.models import Torrent, pick_for_removal
from plex_queue.place import is_complete, parse_finished
from plex_queue.sshutil import adopt_pinned_address, host_pinned, ssh_options
from plex_queue.vm import DelugeError, GuestAddress

log = logging.getLogger(__name__)


class Deluge:
    def __init__(self, config: Config, address: GuestAddress | None = None):
        self.config = config
        self.address = address or GuestAddress(config.ssh_host)
        self.host = DownloadHost(config, self.address)
        self._process: subprocess.Popen | None = None
        self._client: DelugeRPCClient | None = None
        self._lock = threading.Lock()
        self._tunnel_lock = threading.Lock()
        self._tunnel_host = ""
        self.boot_note = ""

    def close(self) -> None:
        self._stop_owned_tunnel()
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
        if self.config.download_mode == "local" and not self._local_files_safe_to_delete(info_hash):
            raise DelugeError(
                "Refusing to delete local torrent files outside the download folder."
            )
        self._call("core.remove_torrent", info_hash.lower(), True)

    def _torrent_status_fields(self, info_hash: str, keys: list[str]) -> dict:
        status = self._call(
            "core.get_torrents_status",
            {"id": [info_hash.lower()]},
            keys,
        )
        if not isinstance(status, dict):
            return {}
        wanted = info_hash.lower()
        for key, fields in status.items():
            if _text(key).lower() == wanted and isinstance(fields, dict):
                return fields
        return {}

    def _torrent_save_path(self, info_hash: str) -> str:
        fields = self._torrent_status_fields(info_hash, ["save_path"])
        return _text(fields.get("save_path") or fields.get(b"save_path") or "")

    def _torrent_files(self, info_hash: str) -> list[str]:
        fields = self._torrent_status_fields(info_hash, ["files"])
        files = fields.get("files") or fields.get(b"files") or []
        paths = []
        if isinstance(files, list):
            for item in files:
                if isinstance(item, dict):
                    paths.append(_text(item.get("path") or item.get(b"path") or ""))
        return [path for path in paths if path]

    def _local_files_safe_to_delete(self, info_hash: str) -> bool:
        from plex_queue.config import _protected_library_paths

        save_path = self._torrent_save_path(info_hash)
        protected = _protected_library_paths(
            self.config.roots,
            self.config.movie_dirs,
            self.config.show_dirs,
            self.config.trash_dir,
            self.config.tidy_buckets,
        )
        if not local_save_path_safe_to_delete(
            save_path,
            self.config.deluge_download_location,
            protected,
        ):
            return False
        return local_torrent_files_safe_to_delete(
            save_path,
            self._torrent_files(info_hash),
            self.config.deluge_download_location,
        )

    def remove(self, needle: str, delete_files: bool) -> str:
        torrents = self.list_torrents()
        chosen, error = pick_for_removal(torrents, needle)
        if error or chosen is None:
            return error or "Nothing in Deluge matches that."
        if (
            delete_files
            and self.config.download_mode == "local"
            and not self._local_files_safe_to_delete(chosen.hash)
        ):
            return "Refusing to delete files outside the download folder."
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
            self._rpc_port(),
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

    def _rpc_port(self) -> int:
        if self.config.download_mode == "local":
            return self.config.ssh_remote_port
        return self.config.ssh_local_port

    def _forwards_ready(self) -> bool:
        if self.config.download_mode == "local":
            if not _port_open(self.config.ssh_remote_port):
                return False
            torznab = self.config.torznab
            if torznab is not None and not _port_open(torznab.local_port):
                return False
            return True
        if not _port_open(self.config.ssh_local_port):
            return False
        torznab = self.config.torznab
        if torznab is not None and not _port_open(torznab.local_port):
            return False
        return True

    def _forward_ports(self) -> list[int]:
        ports = [self.config.ssh_local_port]
        torznab = self.config.torznab
        if torznab is not None:
            ports.append(torznab.local_port)
        return ports

    def _any_local_forward_open(self) -> bool:
        if self.config.download_mode == "local":
            return False
        for port in self._forward_ports():
            owners = _listen_pids(port)
            if owners is None or owners or _port_open(port):
                return True
        return False

    def _owned_forwards_ready(self) -> bool:
        if self.config.download_mode == "local":
            return self._forwards_ready()
        if self._process is None or self._process.poll() is not None:
            return False
        owner = self._process.pid
        for port in self._forward_ports():
            owners = _listen_pids(port)
            if owners is None or owner not in owners:
                return False
        return True

    def _wait_for_local_forwards_closed(self) -> None:
        deadline = time.time() + 3
        while time.time() < deadline:
            if not self._any_local_forward_open():
                return
            time.sleep(0.1)

    def _stop_owned_tunnel(self) -> None:
        proc = self._process
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    log.debug("deluge_remote.Deluge._stop_owned_tunnel: handled subprocess.TimeoutExpired", exc_info=True)
                    proc.kill()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        log.debug("deluge_remote.Deluge._stop_owned_tunnel: kill wait timed out", exc_info=True)
            self._wait_for_local_forwards_closed()
        self._process = None
        self._tunnel_host = ""

    def _ensure_tunnel(self) -> None:
        if self.config.download_mode == "local":
            return
        status = self.host.ensure_ready()
        if status == "started":
            self.boot_note = f"Started {self.host.name}."
        host = self.address.current
        if not host_pinned(host, self.config.ssh_known_hosts):
            if not adopt_pinned_address(host, self.config.ssh_known_hosts):
                raise DelugeError(
                    "The download host address changed, and its SSH host key does not match the pinned key."
                )
            from plex_queue.securefs import protect_file

            protect_file(self.config.ssh_known_hosts)
        if (
            self._process
            and self._process.poll() is None
            and self._owned_forwards_ready()
            and self._tunnel_host == host
        ):
            return
        if self._process is not None:
            self._stop_owned_tunnel()
        if self._any_local_forward_open():
            raise DelugeError(
                "Local Deluge/Jackett ports are already in use by another tunnel. "
                "Stop the running plex-queue bot, then try again."
            )
        key = self.config.ssh_key
        if not key.exists():
            raise DelugeError(
                f"SSH key not found at {key}. Run scripts\\setup.ps1, then install the key on the download host."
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
                self._stop_owned_tunnel()
                raise DelugeError(
                    "SSH to the download host failed. Install the plex-queue key, then try again."
                )
            if self._process.poll() is None and self._owned_forwards_ready():
                self._tunnel_host = host
                return
            time.sleep(0.2)
        self._stop_owned_tunnel()
        raise DelugeError("SSH tunnel to Deluge did not open.")


def local_save_path_safe_to_delete(
    save_path: str,
    download_location: str,
    library_roots: tuple[Path, ...] | list[Path],
) -> bool:
    """True only when a local torrent folder stays inside the download root."""
    from plex_queue.place import safe_save_path
    from plex_queue.sidecars import final_path, is_link_or_junction

    location = (download_location or "").replace("\\", "/").rstrip("/")
    if not location or safe_save_path(save_path, (location,)) is None:
        return False
    save = Path(save_path)
    download = Path(download_location)
    try:
        if os.path.lexists(save) and is_link_or_junction(save):
            return False
        if os.path.lexists(download) and is_link_or_junction(download):
            return False
        resolved = final_path(save)
        root = final_path(download)
    except OSError:
        return False
    if resolved != root and root not in resolved.parents:
        return False
    current = save
    while True:
        if os.path.lexists(current) and is_link_or_junction(current):
            return False
        if current == download or current.parent == current:
            break
        current = current.parent
    for item in library_roots:
        try:
            library = final_path(Path(item))
        except OSError:
            continue
        if resolved == library or library in resolved.parents or resolved in library.parents:
            return False
    return True


def local_torrent_files_safe_to_delete(
    save_path: str,
    files: list[str],
    download_location: str,
) -> bool:
    """Check only this torrent's files, not unrelated siblings in the download folder."""
    from plex_queue.place import remote_join
    from plex_queue.sidecars import final_path, is_link_or_junction

    location = (download_location or "").replace("\\", "/").rstrip("/")
    try:
        root = final_path(Path(download_location))
    except OSError:
        return False
    if not files:
        return _save_tree_has_no_links(save_path, download_location, root)
    for relative in files:
        joined = remote_join(save_path, relative, (location,))
        if joined is None:
            return False
        path = Path(joined)
        current = path
        while True:
            if os.path.lexists(current) and is_link_or_junction(current):
                return False
            if current == Path(download_location) or current.parent == current:
                break
            current = current.parent
        try:
            resolved = final_path(path)
        except OSError:
            return False
        if resolved != root and root not in resolved.parents:
            return False
    return True


def _save_tree_has_no_links(save_path: str, download_location: str, root: Path) -> bool:
    """When Deluge lists no files, still refuse links under this torrent folder."""
    from plex_queue.sidecars import final_path, is_link_or_junction

    save = Path(save_path)
    try:
        if os.path.lexists(save) and is_link_or_junction(save):
            return False
        resolved = final_path(save)
    except OSError:
        return False
    if resolved != root and root not in resolved.parents:
        return False
    if not save.exists():
        return True
    try:
        for current in save.rglob("*"):
            if is_link_or_junction(current):
                return False
            try:
                target = final_path(current)
            except OSError:
                return False
            if target != root and root not in target.parents:
                return False
    except OSError:
        return False
    return True


def _listen_pids(port: int) -> set[int] | None:
    """PIDs listening on 127.0.0.1/::1/any for this TCP port. None if lookup failed."""
    try:
        if os.name == "nt":
            return _windows_listen_pids(port)
        if Path("/proc/net/tcp").exists():
            return _linux_listen_pids(port)
    except OSError:
        log.debug("deluge_remote._listen_pids: handled OSError", exc_info=True)
        return None
    return None


def _windows_listen_pids(port: int) -> set[int]:
    import ctypes
    from ctypes import wintypes

    class MIB_TCPROW_OWNER_PID(ctypes.Structure):
        _fields_ = [
            ("dwState", wintypes.DWORD),
            ("dwLocalAddr", wintypes.DWORD),
            ("dwLocalPort", wintypes.DWORD),
            ("dwRemoteAddr", wintypes.DWORD),
            ("dwRemotePort", wintypes.DWORD),
            ("dwOwningPid", wintypes.DWORD),
        ]

    class MIB_TCP6ROW_OWNER_PID(ctypes.Structure):
        _fields_ = [
            ("ucLocalAddr", ctypes.c_ubyte * 16),
            ("dwLocalScopeId", wintypes.DWORD),
            ("dwLocalPort", wintypes.DWORD),
            ("ucRemoteAddr", ctypes.c_ubyte * 16),
            ("dwRemoteScopeId", wintypes.DWORD),
            ("dwRemotePort", wintypes.DWORD),
            ("dwState", wintypes.DWORD),
            ("dwOwningPid", wintypes.DWORD),
        ]

    iphlpapi = ctypes.WinDLL("iphlpapi")
    get_table = iphlpapi.GetExtendedTcpTable
    get_table.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
    ]
    get_table.restype = wintypes.DWORD
    listen_state = 2
    owner_pid_listener = 3
    insufficient_buffer = 122
    pids: set[int] = set()
    for family, row_type in ((2, MIB_TCPROW_OWNER_PID), (23, MIB_TCP6ROW_OWNER_PID)):
        buf = None
        status = insufficient_buffer
        for _attempt in range(5):
            size = wintypes.DWORD(0)
            get_table(None, ctypes.byref(size), False, family, owner_pid_listener, 0)
            if size.value == 0:
                buf = None
                status = 0
                break
            buf = ctypes.create_string_buffer(size.value + 256)
            size = wintypes.DWORD(len(buf))
            status = get_table(buf, ctypes.byref(size), False, family, owner_pid_listener, 0)
            if status == 0:
                break
            if status != insufficient_buffer:
                raise OSError(status)
        if status != 0:
            raise OSError(status)
        if buf is None:
            continue
        count = ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD)).contents.value
        offset = ctypes.sizeof(wintypes.DWORD)
        row_size = ctypes.sizeof(row_type)
        for index in range(count):
            row = row_type.from_buffer_copy(buf, offset + index * row_size)
            local_port = socket.ntohs(row.dwLocalPort & 0xFFFF)
            if local_port != port:
                continue
            if family == 2 and row.dwState != listen_state:
                continue
            if family == 23 and row.dwState != listen_state:
                continue
            pids.add(int(row.dwOwningPid))
    return pids


def _linux_listen_pids(port: int) -> set[int]:
    inodes: set[str] = set()
    for table in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        if not table.exists():
            continue
        for line in table.read_text(encoding="utf-8").splitlines()[1:]:
            parts = line.split()
            if len(parts) < 10 or parts[3] != "0A":
                continue
            local = parts[1]
            try:
                local_port = int(local.rsplit(":", 1)[1], 16)
            except (IndexError, ValueError):
                continue
            if local_port == port:
                inodes.add(parts[9])
    if not inodes:
        return set()
    pids: set[int] = set()
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        fd_dir = proc / "fd"
        try:
            for fd in fd_dir.iterdir():
                try:
                    target = os.readlink(fd)
                except OSError:
                    continue
                if target.startswith("socket:[") and target[8:-1] in inodes:
                    pids.add(int(proc.name))
                    break
        except OSError:
            continue
    return pids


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
