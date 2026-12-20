from __future__ import annotations

import logging
import socket

from plex_queue.config import Config, download_host_is_this_pc, safe_download_connect_ip
from plex_queue.vm import DelugeError, GuestAddress, ensure_running, guest_answering, guest_reachable

log = logging.getLogger(__name__)


class DownloadHost:
    """Where Deluge runs: this PC, a local Hyper-V VM, or another SSH host."""

    def __init__(self, config: Config, address: GuestAddress | None = None):
        self.config = config
        self.address = address or GuestAddress(config.ssh_host)

    @property
    def name(self) -> str:
        return self.config.host_label

    @property
    def mode(self) -> str:
        return self.config.download_mode

    def uses_ssh(self) -> bool:
        return self.config.uses_ssh

    def current_host(self) -> str:
        if self.address.current:
            return self.address.current
        return self.config.ssh_host

    def reachable(self) -> bool:
        if self.mode == "local":
            return _port_open("127.0.0.1", self.config.ssh_remote_port)
        host = self.config.ssh_host if self.mode == "ssh" else self.current_host()
        try:
            connect_ip = self._connect_ip(host, required=False)
        except DelugeError:
            return False
        if connect_ip is None:
            return False
        if self.mode == "ssh":
            ok = bool(connect_ip) and guest_reachable(connect_ip, 22)
            if ok:
                self.address.current = connect_ip
            return ok
        return guest_answering(self.config.vm_name, connect_ip, 22)

    def ensure_ready(self) -> str:
        """Return running, started, or local. SSH hosts are never powered on."""
        if self.mode == "local":
            if not self.reachable():
                raise DelugeError(
                    f"Deluge is not answering on 127.0.0.1:{self.config.ssh_remote_port}."
                )
            self.address.current = "127.0.0.1"
            return "local"
        if self.mode == "ssh":
            host = self.config.ssh_host
            connect_ip = self._connect_ip(host, required=True)
            if connect_ip is None:
                raise DelugeError(f"{self.name} resolved to this PC and was refused.")
            if not connect_ip or not guest_reachable(connect_ip, 22):
                raise DelugeError(
                    f"{self.name} did not answer on {host or 'the configured host'}:22."
                )
            self.address.current = connect_ip
            return "running"
        host = self.current_host()
        connect_ip = self._connect_ip(host, required=False)
        if connect_ip is None:
            raise DelugeError(f"{self.name} resolved to this PC and was refused.")
        status = ensure_running(
            self.config.vm_name,
            connect_ip,
            address=self.address,
        )
        host = self.current_host()
        connect_ip = self._connect_ip(host, required=True)
        if connect_ip is None:
            raise DelugeError(f"{self.name} resolved to this PC and was refused.")
        if not connect_ip:
            raise DelugeError(f"{self.name} did not resolve {host or 'the configured host'}.")
        self.address.current = connect_ip
        return status

    def _connect_ip(self, host: str, *, required: bool) -> str | None:
        """Return a resolved connect address, '' to fall back, or None if this PC."""
        if not host:
            return "" if not required else None
        if download_host_is_this_pc(host, unresolved_is_unsafe=False):
            return None
        try:
            return safe_download_connect_ip(host)
        except ValueError as exc:
            if "not allowed" in str(exc):
                return None
            if required:
                raise DelugeError(
                    f"{self.name} did not resolve {host}."
                ) from exc
            return ""

    def starting_message(self) -> str:
        if self.mode == "hyperv":
            return f"{self.name} is off. Starting it..."
        return f"{self.name} is not reachable."


def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.4):
            return True
    except OSError:
        log.debug("host._port_open: handled OSError", exc_info=True)
        return False
