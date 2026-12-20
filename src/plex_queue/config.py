from __future__ import annotations

import ctypes
import ipaddress
import logging
import os
import re
import socket
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

import yaml

from plex_queue.place import general_dirs

log = logging.getLogger(__name__)

# Placeholder values allowed at load time so setup can finish editing config.yaml.
_SETUP_SECRET_PLACEHOLDERS = frozenset({"", "change-this-secret"})
_MIN_SETUP_SECRET_LEN = 16
_TORZNAB_KEY_PLACEHOLDERS = frozenset({"", "PUT_TORZNAB_API_KEY_HERE", "change-me"})
_OPENSUBTITLES_KEY_PLACEHOLDERS = frozenset({
    "", "PUT_OPENSUBTITLES_API_KEY_HERE", "change-me",
})
DOWNLOAD_MODES = frozenset({"local", "hyperv", "ssh"})
_HOST_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,253}")
_IP_LIKE_HOST = re.compile(r"(?:0x[0-9A-Fa-f]+|\d+)(?:\.(?:0x[0-9A-Fa-f]+|\d+))*")
_CGNAT = ipaddress.ip_network("100.64.0.0/10")


@dataclass(frozen=True)
class TorznabConfig:
    """Jackett/Prowlarr Torznab via SSH local forward to the Deluge VM."""

    url: str
    api_key: str
    local_port: int
    remote_port: int


@dataclass(frozen=True)
class OpenSubtitlesConfig:
    """OpenSubtitles.com REST API for English sidecar downloads."""

    api_key: str
    languages: tuple[str, ...]
    every_seconds: int
    batch_size: int
    user_agent: str
    username: str = ""
    password: str = ""


@dataclass(frozen=True)
class Config:
    path: Path
    token: str
    setup_secret: str
    owner_id: int
    allowed_user_ids: tuple[int, ...]
    deluge_username: str
    deluge_password: str
    deluge_download_location: str
    ssh_host: str
    ssh_user: str
    ssh_key: Path
    ssh_local_port: int
    ssh_remote_port: int
    ssh_known_hosts: Path
    ssh_allow_tofu: bool
    min_height: int
    plex_db: Path | None
    roots: tuple[Path, ...]
    search_endpoint: str
    vm_name: str
    data_dir: Path
    movie_dirs: tuple[Path, ...]
    show_dirs: tuple[Path, ...]
    trash_dir: Path | None
    import_margin: int
    import_every: int
    tidy_auto: bool
    tidy_history_keep: int
    tidy_buckets: dict[str, tuple[Path, ...]]
    guest_hourly_limit: int
    guest_max_active: int
    otel_enabled: bool
    otel_endpoint: str
    otel_service_name: str
    torznab: TorznabConfig | None = None
    opensubtitles: OpenSubtitlesConfig | None = None
    # Loose per-hour cap on title lookups (any outcome). Not the visible budget:
    # only requests that add a torrent spend guest_hourly_limit.
    guest_lookup_limit: int = 60
    # local: Deluge on this PC. hyperv: VM on this PC. ssh: another machine.
    download_mode: str = "hyperv"
    download_name: str = ""
    auto_drop_upgrades: bool = True

    @property
    def host_label(self) -> str:
        return (self.download_name or self.vm_name or "download host").strip()

    @property
    def uses_ssh(self) -> bool:
        return self.download_mode in {"hyperv", "ssh"}

    @property
    def ready(self) -> bool:
        return not self.token.startswith("PUT_") and bool(self.token.strip())

    @property
    def setup_secret_ready(self) -> bool:
        return setup_secret_ok(self.setup_secret)


def setup_secret_ok(value: str) -> bool:
    text = str(value or "")
    if text in _SETUP_SECRET_PLACEHOLDERS:
        return False
    return len(text) >= _MIN_SETUP_SECRET_LEN


def load_config(path: Path | str | None = None) -> Config:
    path = Path(path) if path else Path("config.yaml")
    if not path.exists():
        raise SystemExit(
            f"Missing {path}. Copy config.example.yaml to config.yaml and fill it in."
        )
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    telegram = raw.get("telegram") or {}
    deluge = raw.get("deluge") or {}
    ssh = deluge.get("ssh") or {}
    library = raw.get("library") or {}
    search = raw.get("search") or {}
    vm = raw.get("vm") or {}
    download = raw.get("download") if isinstance(raw.get("download"), dict) else {}
    incoming = raw.get("import") or {}
    tidy = raw.get("tidy") or {}
    otel = raw.get("otel") or {}
    root = path.parent
    plex = library.get("plex_db")
    roots = tuple(_expand(item) for item in library.get("roots") or [])
    settings = _download_settings(download, ssh, vm, deluge, roots)
    every = max(1, int(incoming.get("every_minutes") or 10))
    margin_gb = float(incoming.get("margin_gb") or 2)
    movie_dirs = _dirs(incoming.get("movies"), roots, "movie")
    show_dirs = _dirs(incoming.get("shows"), roots, "show")
    from plex_queue.tidy import derive_buckets

    explicit = tidy.get("buckets") or None
    if explicit:
        explicit = {
            str(name): tuple(_expand(item) for item in (values or []))
            for name, values in explicit.items()
        }
    setup_secret = str(telegram.get("setup_secret") or "")
    if setup_secret not in _SETUP_SECRET_PLACEHOLDERS and not setup_secret_ok(setup_secret):
        raise SystemExit(
            f"telegram.setup_secret must be at least {_MIN_SETUP_SECRET_LEN} characters "
            "(or leave the placeholder until you set a real one)."
        )
    raw_auto_drop = incoming.get("auto_drop_upgrades")
    if raw_auto_drop is None:
        auto_drop_upgrades = True
    elif isinstance(raw_auto_drop, bool):
        auto_drop_upgrades = raw_auto_drop
    else:
        raise SystemExit("import.auto_drop_upgrades must be true or false (unquoted).")
    trash_dir = _expand(str(incoming["trash_dir"])) if incoming.get("trash_dir") else None
    tidy_buckets = derive_buckets(roots, movie_dirs, show_dirs, explicit)
    if settings["mode"] == "local":
        _reject_unsafe_local_download(
            settings["download_location"],
            _protected_library_paths(roots, movie_dirs, show_dirs, trash_dir, tidy_buckets),
        )
    return Config(
        path=path,
        token=str(telegram.get("token") or ""),
        setup_secret=setup_secret,
        owner_id=int(telegram.get("owner_id") or 0),
        allowed_user_ids=tuple(int(item) for item in telegram.get("allowed_user_ids") or []),
        deluge_username=str(deluge.get("username") or "localclient"),
        deluge_password=str(deluge.get("password") or ""),
        deluge_download_location=settings["download_location"],
        ssh_host=settings["host"],
        ssh_user=settings["user"],
        ssh_key=settings["key"],
        ssh_local_port=settings["local_port"],
        ssh_remote_port=settings["remote_port"],
        ssh_known_hosts=(
            _expand(settings["known_hosts"]) if settings["known_hosts"]
            else root / "data" / "ssh_known_hosts"
        ),
        ssh_allow_tofu=settings["allow_tofu"],
        min_height=int(library.get("min_height") or 1080),
        plex_db=_expand(plex) if plex else None,
        roots=roots,
        search_endpoint=validate_search_endpoint(
            str(search.get("endpoint") or "https://apibay.org/q.php")
        ),
        vm_name=settings["vm_name"],
        data_dir=root / "data",
        movie_dirs=movie_dirs,
        show_dirs=show_dirs,
        trash_dir=trash_dir,
        import_margin=int(margin_gb * 1024 ** 3),
        import_every=every * 60,
        auto_drop_upgrades=auto_drop_upgrades,
        tidy_auto=bool(tidy.get("auto") or False),
        tidy_history_keep=max(50, _int_setting(tidy.get("history_keep"), 2000)),
        tidy_buckets=tidy_buckets,
        guest_hourly_limit=max(1, _int_setting(telegram.get("guest_hourly_limit"), 5)),
        # 0 is a real value here: it turns the per-guest active cap off.
        guest_max_active=max(0, _int_setting(telegram.get("guest_max_active"), 3)),
        guest_lookup_limit=max(1, _int_setting(telegram.get("guest_lookup_limit"), 60)),
        otel_enabled=bool(otel.get("enabled") or False),
        otel_endpoint=str(otel.get("endpoint") or "http://127.0.0.1:4317").strip(),
        otel_service_name=str(otel.get("service_name") or "plex-queue").strip()
        or "plex-queue",
        torznab=_torznab_for_mode(
            validate_torznab_config(
                search.get("torznab"),
                ssh_local_port=settings["local_port"],
            ),
            settings["mode"],
        ),
        opensubtitles=validate_opensubtitles_config(raw.get("opensubtitles")),
        download_mode=settings["mode"],
        download_name=settings["name"],
    )


def _int_setting(raw, default: int) -> int:
    """Integer from YAML; only a missing or blank value falls back to the default."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    return int(raw)


def validate_search_endpoint(endpoint: str, *, resolve: bool = True) -> str:
    """Require https and refuse private/special targets (SSRF via config).

    When ``resolve`` is true (default), DNS answers must also be public —
    hostnames that resolve only to RFC1918/link-local/etc. are rejected.
    """
    text = str(endpoint or "").strip()
    if not text:
        raise SystemExit("search.endpoint is empty.")
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme.lower() != "https":
        raise SystemExit("search.endpoint must use https://")
    if parsed.username or parsed.password:
        raise SystemExit("search.endpoint must not include credentials.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise SystemExit("search.endpoint is missing a host.")
    if host in {"localhost", "metadata.google.internal"} or host.endswith(".localhost"):
        raise SystemExit(f"search.endpoint host is not allowed: {host}")
    if host.endswith(".local") or host.endswith(".internal"):
        raise SystemExit(f"search.endpoint host is not allowed: {host}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        log.debug("config.validate_search_endpoint: handled ValueError", exc_info=True)
        ip = None
    if ip is not None:
        _reject_special_ip(ip, host)
    elif resolve:
        _assert_public_dns(host)
    return text


def validate_torznab_config(
    raw, *, ssh_local_port: int | None = None,
) -> TorznabConfig | None:
    """Optional Torznab block: http loopback only, matched to SSH local_port."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise SystemExit("search.torznab must be a mapping with url, api_key, ports.")
    url = str(raw.get("url") or "").strip()
    api_key = str(raw.get("api_key") or "").strip()
    try:
        local_port = int(raw.get("local_port"))
        remote_port = int(raw.get("remote_port"))
    except (TypeError, ValueError) as exc:
        raise SystemExit(
            "search.torznab.local_port and remote_port must be integers."
        ) from exc
    if not (1 <= local_port <= 65535) or not (1 <= remote_port <= 65535):
        raise SystemExit("search.torznab ports must be between 1 and 65535.")
    if ssh_local_port is not None and local_port == int(ssh_local_port):
        raise SystemExit(
            "search.torznab.local_port must differ from deluge.ssh.local_port "
            "(both are SSH -L binds on 127.0.0.1)."
        )
    if api_key in _TORZNAB_KEY_PLACEHOLDERS:
        raise SystemExit("search.torznab.api_key is missing (set the Jackett/Prowlarr key).")
    if not url:
        raise SystemExit("search.torznab.url is empty.")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "http":
        raise SystemExit(
            "search.torznab.url must use http:// (SSH tunnel to 127.0.0.1 only)."
        )
    if parsed.username or parsed.password:
        raise SystemExit("search.torznab.url must not include credentials.")
    host = (parsed.hostname or "").strip().lower()
    if host not in {"127.0.0.1", "localhost"}:
        raise SystemExit(
            "search.torznab.url host must be 127.0.0.1 or localhost "
            "(reach the VM aggregator only via the SSH local forward)."
        )
    if parsed.port is None:
        raise SystemExit(
            "search.torznab.url must include an explicit port matching local_port."
        )
    if int(parsed.port) != local_port:
        raise SystemExit(
            "search.torznab.url port must equal search.torznab.local_port."
        )
    # Normalize host to IPv4 loopback so fetch never follows localhost DNS tricks.
    path = parsed.path or "/"
    safe = f"http://127.0.0.1:{local_port}{path}"
    return TorznabConfig(
        url=safe,
        api_key=api_key,
        local_port=local_port,
        remote_port=remote_port,
    )


def validate_opensubtitles_config(raw) -> OpenSubtitlesConfig | None:
    """Optional OpenSubtitles block; disabled/absent returns None."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise SystemExit("opensubtitles must be a mapping with api_key.")
    if raw.get("enabled") is False:
        return None
    api_key = str(raw.get("api_key") or "").strip()
    if api_key in _OPENSUBTITLES_KEY_PLACEHOLDERS:
        raise SystemExit(
            "opensubtitles.api_key is missing "
            "(register an app at opensubtitles.com and set the key)."
        )
    languages_raw = raw.get("languages") or ["en"]
    if isinstance(languages_raw, str):
        languages = tuple(
            part.strip().lower() for part in languages_raw.split(",") if part.strip()
        )
    else:
        languages = tuple(str(item).strip().lower() for item in languages_raw if str(item).strip())
    if not languages:
        languages = ("en",)
    every = max(1, int(raw.get("every_minutes") or 30))
    batch = max(1, min(50, int(raw.get("batch_size") or 5)))
    user_agent = str(raw.get("user_agent") or "plex-queue v1").strip() or "plex-queue v1"
    username = str(raw.get("username") or "").strip()
    password = str(raw.get("password") or "")
    if username and not password:
        raise SystemExit("opensubtitles.password is required when username is set.")
    return OpenSubtitlesConfig(
        api_key=api_key,
        languages=languages,
        every_seconds=every * 60,
        batch_size=batch,
        user_agent=user_agent,
        username=username,
        password=password,
    )


def _reject_special_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, label: str) -> None:
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        raise SystemExit(f"search.endpoint must not target a private or special IP: {label}")


def _assert_public_dns(host: str) -> None:
    try:
        answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SystemExit(f"search.endpoint host could not be resolved: {host}") from exc
    if not answers:
        raise SystemExit(f"search.endpoint host could not be resolved: {host}")
    for entry in answers:
        address = entry[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            log.debug("config._assert_public_dns: handled ValueError", exc_info=True)
            continue
        _reject_special_ip(ip, f"{host} -> {address}")


def _expand(value: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(value)))


def _download_settings(
    download: dict, ssh: dict, vm: dict, deluge: dict, roots: tuple[Path, ...] = (),
) -> dict:
    """Read download.mode, falling back to the legacy vm + deluge.ssh layout."""
    location = str(
        download.get("download_location")
        or deluge.get("download_location")
        or ""
    ).strip()
    # POSIX download folders must stay POSIX on Windows.
    if download:
        mode = str(download.get("mode") or "hyperv").strip().lower()
        if mode not in DOWNLOAD_MODES:
            raise SystemExit("download.mode must be local, hyperv, or ssh.")
        name = str(
            download.get("name") or download.get("vm_name") or vm.get("name") or ""
        ).strip()
        host = str(download.get("host") or "").strip()
        if not host or host.startswith("PUT_"):
            host = str(ssh.get("host") or "").strip()
        user = str(download.get("user") or ssh.get("user") or "").strip()
        key_raw = download.get("key_path") or ssh.get("key_path")
        local_port = int(download.get("local_port") or ssh.get("local_port") or 15884)
        remote_port = int(download.get("remote_port") or ssh.get("remote_port") or 58846)
        known_hosts = str(download.get("known_hosts") or ssh.get("known_hosts") or "")
        allow_tofu = bool(
            download.get("allow_tofu")
            if "allow_tofu" in download
            else ssh.get("allow_tofu") or False
        )
        vm_name = str(download.get("vm_name") or vm.get("name") or name or "UbuntuClean")
    else:
        mode = "hyperv"
        name = str(vm.get("name") or "UbuntuClean").strip()
        host = str(ssh.get("host") or "").strip()
        user = str(ssh.get("user") or "").strip()
        key_raw = ssh.get("key_path")
        local_port = int(ssh.get("local_port") or 15884)
        remote_port = int(ssh.get("remote_port") or 58846)
        known_hosts = str(ssh.get("known_hosts") or "")
        allow_tofu = bool(ssh.get("allow_tofu") or False)
        vm_name = name or "UbuntuClean"
    if mode == "local":
        if not location.strip():
            raise SystemExit(
                "download.mode local needs deluge.download_location "
                "or download.download_location."
            )
        location = str(_expand(location))
        _reject_unsafe_local_download(location, roots)
        location = _canonical_local_download_location(location)
        _reject_unsafe_local_download(location, roots)
        return {
            "mode": mode,
            "name": name or "this PC",
            "host": "127.0.0.1",
            "user": user,
            "key": _ssh_key(key_raw, required=False),
            "local_port": local_port,
            "remote_port": remote_port,
            "known_hosts": known_hosts,
            "allow_tofu": False,
            "vm_name": vm_name,
            "download_location": location,
        }
    if host and not host.startswith("PUT_"):
        host = validate_download_host(host)
    if download and host and not host.startswith("PUT_") and not user:
        raise SystemExit("download.user is required for hyperv and ssh modes.")
    if location:
        location = _require_posix_download_location(location)
    return {
        "mode": mode,
        "name": name or vm_name or host or "download host",
        "host": host,
        "user": user,
        "key": _ssh_key(key_raw, required=True),
        "local_port": local_port,
        "remote_port": remote_port,
        "known_hosts": known_hosts,
        "allow_tofu": allow_tofu,
        "vm_name": vm_name,
        "download_location": location,
    }


def _torznab_for_mode(torznab: TorznabConfig | None, mode: str) -> TorznabConfig | None:
    """Local mode talks to Jackett on its real port; SSH modes keep the tunnel port."""
    if torznab is None or mode != "local":
        return torznab
    parsed = urllib.parse.urlparse(torznab.url)
    path = parsed.path or "/"
    return TorznabConfig(
        url=f"http://127.0.0.1:{torznab.remote_port}{path}",
        api_key=torznab.api_key,
        local_port=torznab.remote_port,
        remote_port=torznab.remote_port,
    )


def _require_posix_download_location(location: str) -> str:
    """Remote Deluge folders must stay POSIX paths on the download host."""
    text = (location or "").strip()
    normalized = text.replace("\\", "/")
    if (
        not normalized.startswith("/")
        or normalized.startswith("//")
        or (len(text) >= 2 and text[1] == ":")
    ):
        raise SystemExit(
            "Remote download_location must be a POSIX path such as /home/ttt/Downloads."
        )
    parts = []
    for part in normalized.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            raise SystemExit(
                "Remote download_location must be a POSIX path such as /home/ttt/Downloads."
            )
        parts.append(part)
    if not parts:
        raise SystemExit(
            "Remote download_location must be a POSIX path such as /home/ttt/Downloads."
        )
    return "/" + "/".join(parts)


def _canonical_local_download_location(location: str) -> str:
    try:
        from plex_queue.sidecars import final_path

        return str(final_path(Path(location)))
    except OSError as exc:
        raise SystemExit(f"download_location is not usable: {location}") from exc


def _reject_unsafe_local_download(location: str, roots: tuple[Path, ...]) -> None:
    from plex_queue.sidecars import is_link_or_junction

    path = _expand(location)
    raw = str(path)
    incoming = (location or "").replace("\\", "/")
    expanded = raw.replace("\\", "/")
    if raw.startswith("\\\\") or raw.startswith("//") or incoming.startswith("//"):
        raise SystemExit("Local download_location cannot be a network path.")
    if os.name == "nt" and (
        (incoming.startswith("/") and not incoming.startswith("//"))
        or (
            expanded.startswith("/")
            and not expanded.startswith("//")
            and not (len(expanded) >= 2 and expanded[1] == ":")
        )
    ):
        raise SystemExit(
            "Local download_location must be a Windows folder such as D:\\Downloads."
        )
    if not path.is_absolute():
        raise SystemExit("Local download_location must be an absolute folder.")
    if os.path.lexists(path) and is_link_or_junction(path):
        raise SystemExit("Local download_location cannot be a symlink or junction.")
    try:
        from plex_queue.sidecars import final_path

        download = final_path(path)
    except OSError as exc:
        raise SystemExit(f"download_location is not usable: {location}") from exc
    if download.parent == download or download == Path(download.anchor):
        raise SystemExit("Local download_location cannot be a drive root.")
    home = final_path(Path.home())
    ssh_dir = final_path(home.joinpath(".ssh"))
    blocked = [
        final_path(Path(os.environ.get("SystemRoot") or r"C:\Windows")),
        ssh_dir,
        final_path(Path(__file__).resolve().parents[2]),
    ]
    if download == home:
        raise SystemExit("Local download_location cannot be the user profile folder.")
    for banned in blocked:
        if download == banned or banned in download.parents or download in banned.parents:
            raise SystemExit(
                "Local download_location cannot be inside a system, profile, or app folder."
            )
    for root in roots:
        try:
            library = final_path(Path(root).expanduser())
        except OSError:
            continue
        if download == library or library in download.parents or download in library.parents:
            raise SystemExit(
                "Local download_location must stay outside the Plex library roots."
            )


def _protected_library_paths(
    roots: tuple[Path, ...],
    movie_dirs: tuple[Path, ...],
    show_dirs: tuple[Path, ...],
    trash_dir: Path | None,
    tidy_buckets: dict[str, tuple[Path, ...]],
) -> tuple[Path, ...]:
    paths = list(roots) + list(movie_dirs) + list(show_dirs)
    if trash_dir is not None:
        paths.append(trash_dir)
    for values in tidy_buckets.values():
        paths.extend(values)
    return tuple(paths)


def _download_ip_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    mapped = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) else None
    candidates = (ip, mapped) if mapped is not None else (ip,)
    return any(
        item.is_unspecified
        or item.is_multicast
        or item.is_link_local
        or item.is_loopback
        or item.is_reserved
        for item in candidates
    )


def _windows_adapter_addresses() -> set[str]:
    """Return every unicast address Windows currently has assigned."""
    if os.name != "nt":
        return set()
    class SocketAddress(ctypes.Structure):
        _fields_ = [
            ("lpSockaddr", ctypes.c_void_p),
            ("iSockaddrLength", ctypes.c_int),
        ]

    class AdapterUnicastAddress(ctypes.Structure):
        pass

    AdapterUnicastAddress._fields_ = [
        ("Length", ctypes.c_ulong),
        ("Flags", ctypes.c_ulong),
        ("Next", ctypes.POINTER(AdapterUnicastAddress)),
        ("Address", SocketAddress),
    ]

    class AdapterAddresses(ctypes.Structure):
        pass

    AdapterAddresses._fields_ = [
        ("Length", ctypes.c_ulong),
        ("IfIndex", ctypes.c_ulong),
        ("Next", ctypes.POINTER(AdapterAddresses)),
        ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.POINTER(AdapterUnicastAddress)),
        ("FirstAnycastAddress", ctypes.c_void_p),
        ("FirstMulticastAddress", ctypes.c_void_p),
        ("FirstDnsServerAddress", ctypes.c_void_p),
        ("DnsSuffix", ctypes.c_wchar_p),
        ("Description", ctypes.c_wchar_p),
        ("FriendlyName", ctypes.c_wchar_p),
        ("PhysicalAddress", ctypes.c_ubyte * 8),
        ("PhysicalAddressLength", ctypes.c_ulong),
        ("Flags", ctypes.c_ulong),
        ("Mtu", ctypes.c_ulong),
        ("IfType", ctypes.c_ulong),
        ("OperStatus", ctypes.c_int),
    ]

    size = ctypes.c_ulong(15000)
    buf = ctypes.create_string_buffer(size.value)
    flags = 0x0002 | 0x0004 | 0x0008  # skip anycast, multicast, DNS servers
    result = ctypes.windll.iphlpapi.GetAdaptersAddresses(
        0, flags, None, buf, ctypes.byref(size)
    )
    if result == 111:  # ERROR_BUFFER_OVERFLOW
        buf = ctypes.create_string_buffer(size.value)
        result = ctypes.windll.iphlpapi.GetAdaptersAddresses(
            0, flags, None, buf, ctypes.byref(size)
        )
    if result != 0:
        log.debug("config._windows_adapter_addresses: GetAdaptersAddresses failed: %s", result)
        return set()
    found: set[str] = set()
    adapter = ctypes.cast(buf, ctypes.POINTER(AdapterAddresses))
    while adapter:
        unicast = adapter.contents.FirstUnicastAddress
        while unicast:
            sockaddr = unicast.contents.Address.lpSockaddr
            length = unicast.contents.Address.iSockaddrLength
            if sockaddr and length >= 8:
                raw = ctypes.string_at(sockaddr, length)
                family = int.from_bytes(raw[0:2], "little")
                try:
                    if family == socket.AF_INET and length >= 8:
                        found.add(socket.inet_ntoa(raw[4:8]))
                    elif family == socket.AF_INET6 and length >= 24:
                        found.add(socket.inet_ntop(socket.AF_INET6, raw[8:24]))
                except OSError:
                    log.debug("config._windows_adapter_addresses: bad sockaddr", exc_info=True)
            unicast = unicast.contents.Next
        adapter = adapter.contents.Next
    return found


def _this_pc_addresses() -> set[str]:
    """Addresses currently assigned to this PC, including LAN and Tailscale."""
    found: set[str] = set(_windows_adapter_addresses())
    names = {socket.gethostname(), socket.getfqdn()}
    for name in names:
        if not name:
            continue
        try:
            _canon, _aliases, ipv4s = socket.gethostbyname_ex(name)
        except OSError:
            ipv4s = []
        found.update(ipv4s)
    probes = (
        (socket.AF_INET, ("1.1.1.1", 80)),
        (socket.AF_INET, ("100.64.0.1", 53)),
        (socket.AF_INET6, ("2606:4700:4700::1111", 80, 0, 0)),
    )
    for family, dest in probes:
        sock = socket.socket(family, socket.SOCK_DGRAM)
        try:
            sock.connect(dest)
            address = sock.getsockname()[0]
            if address:
                found.add(address.split("%", 1)[0])
        except OSError:
            log.debug("config._this_pc_addresses: probe failed", exc_info=True)
        finally:
            sock.close()
    return found


def _address_is_this_pc(address: str, local: set[str] | None = None) -> bool:
    text = (address or "").split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return False
    mapped = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) else None
    candidates = (ip, mapped) if mapped is not None else (ip,)
    if any(item.is_loopback or item.is_unspecified for item in candidates):
        return True
    assigned = local if local is not None else _this_pc_addresses()
    if str(ip) in assigned:
        return True
    return bool(mapped is not None and str(mapped) in assigned)


def download_host_resolves_to_loopback(host: str) -> bool:
    """True when the host currently resolves to this PC."""
    return download_host_is_this_pc(host)


def download_host_is_this_pc(host: str, *, unresolved_is_unsafe: bool = False) -> bool:
    """True when the host is loopback or an address assigned to this PC."""
    text = (host or "").strip().rstrip(".")
    if not text:
        return False
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        ip = None
    if ip is not None:
        return _address_is_this_pc(str(ip))
    try:
        answers = socket.getaddrinfo(text, 22, type=socket.SOCK_STREAM)
    except OSError:
        log.debug("config.download_host_is_this_pc: host did not resolve", exc_info=True)
        return unresolved_is_unsafe
    if not answers:
        return unresolved_is_unsafe
    local = _this_pc_addresses()
    for entry in answers:
        if _address_is_this_pc(entry[4][0], local):
            return True
    return False


def safe_download_connect_ip(host: str) -> str:
    """Resolve once and return an address that is not this PC."""
    text = (host or "").strip().rstrip(".")
    if not text:
        raise ValueError("download.host is required for hyperv and ssh modes.")
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        ip = None
    if ip is not None:
        if ip.version != 4:
            raise ValueError(f"download.host did not resolve: {host}")
        if _download_ip_blocked(ip) or _address_is_this_pc(str(ip)):
            raise ValueError(f"download.host is not allowed: {host}")
        return str(ip)
    try:
        answers = socket.getaddrinfo(text, 22, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"download.host did not resolve: {host}") from exc
    local = _this_pc_addresses()
    chosen = ""
    for entry in answers:
        address = entry[4][0].split("%", 1)[0]
        if _address_is_this_pc(address, local):
            raise ValueError(f"download.host is not allowed: {host}")
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            continue
        if chosen or parsed.version != 4 or _download_ip_blocked(parsed):
            continue
        chosen = address
    if not chosen:
        raise ValueError(f"download.host did not resolve: {host}")
    return chosen


def _reject_loopback_download_dns(host: str, original: str) -> None:
    """Refuse hostnames that resolve to this PC."""
    if download_host_is_this_pc(host):
        raise SystemExit(f"download.host is not allowed: {original}")


def validate_download_host(host: str) -> str:
    """Accept a private/Tailscale IPv4 address or a simple hostname."""
    text = (host or "").strip()
    if not text:
        raise SystemExit("download.host is required for hyperv and ssh modes.")
    # Trailing dots are valid DNS and still resolve, including localhost. and 127.0.0.1.
    hostname = text.rstrip(".")
    if not hostname:
        raise SystemExit(f"download.host is not valid: {text}")
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        lowered = hostname.lower()
        if lowered in {"localhost", "localhost.localdomain"} or lowered.endswith(".localhost"):
            raise SystemExit(f"download.host is not allowed: {text}")
        if hostname.startswith("PUT_"):
            raise SystemExit("download.host is still the placeholder.")
        if _IP_LIKE_HOST.fullmatch(hostname):
            raise SystemExit(f"download.host is not allowed: {text}")
        if not _HOST_NAME.fullmatch(hostname):
            raise SystemExit(f"download.host is not valid: {text}")
        _reject_loopback_download_dns(hostname, text)
        return hostname
    if _download_ip_blocked(ip) or _address_is_this_pc(str(ip)):
        raise SystemExit(f"download.host is not allowed: {text}")
    if ip.version == 4 and (ip.is_private or ip.is_global or ip in _CGNAT):
        return hostname
    raise SystemExit(f"download.host is not allowed: {text}")


def _ssh_key(value, *, required: bool = True) -> Path:
    text = str(value or "").strip()
    if not text:
        if required:
            raise SystemExit("Set deluge.ssh.key_path in config.yaml to the plex-queue private key.")
        return Path()
    path = _expand(text)
    if path == Path(".") or str(path) in {"", "."}:
        raise SystemExit("deluge.ssh.key_path cannot be empty.")
    return path


def download_roots(config: Config) -> tuple[str, ...]:
    location = (config.deluge_download_location or "").replace("\\", "/").rstrip("/")
    if location:
        return (location,)
    if config.download_mode == "local":
        raise SystemExit("Local Deluge needs download_location.")
    return ("/home/ttt/Downloads",)


def _dirs(values, roots, kind: str) -> tuple[Path, ...]:
    if values:
        return tuple(_expand(item) for item in values)
    return general_dirs(roots, kind)
