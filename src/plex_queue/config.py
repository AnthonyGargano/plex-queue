from __future__ import annotations

import ipaddress
import logging
import os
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
    incoming = raw.get("import") or {}
    tidy = raw.get("tidy") or {}
    otel = raw.get("otel") or {}
    root = path.parent
    plex = library.get("plex_db")
    roots = tuple(_expand(item) for item in library.get("roots") or [])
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
    return Config(
        path=path,
        token=str(telegram.get("token") or ""),
        setup_secret=setup_secret,
        owner_id=int(telegram.get("owner_id") or 0),
        allowed_user_ids=tuple(int(item) for item in telegram.get("allowed_user_ids") or []),
        deluge_username=str(deluge.get("username") or "localclient"),
        deluge_password=str(deluge.get("password") or ""),
        deluge_download_location=str(deluge.get("download_location") or ""),
        ssh_host=str(ssh.get("host") or ""),
        ssh_user=str(ssh.get("user") or ""),
        ssh_key=_ssh_key(ssh.get("key_path")),
        ssh_local_port=int(ssh.get("local_port") or 15884),
        ssh_remote_port=int(ssh.get("remote_port") or 58846),
        ssh_known_hosts=_expand(str(ssh.get("known_hosts") or "")) if ssh.get("known_hosts") else root / "data" / "ssh_known_hosts",
        ssh_allow_tofu=bool(ssh.get("allow_tofu") or False),
        min_height=int(library.get("min_height") or 1080),
        plex_db=_expand(plex) if plex else None,
        roots=roots,
        search_endpoint=validate_search_endpoint(
            str(search.get("endpoint") or "https://apibay.org/q.php")
        ),
        vm_name=str(vm.get("name") or "UbuntuClean"),
        data_dir=root / "data",
        movie_dirs=movie_dirs,
        show_dirs=show_dirs,
        trash_dir=_expand(str(incoming["trash_dir"])) if incoming.get("trash_dir") else None,
        import_margin=int(margin_gb * 1024 ** 3),
        import_every=every * 60,
        tidy_auto=bool(tidy.get("auto") or False),
        tidy_history_keep=max(50, _int_setting(tidy.get("history_keep"), 2000)),
        tidy_buckets=derive_buckets(roots, movie_dirs, show_dirs, explicit),
        guest_hourly_limit=max(1, _int_setting(telegram.get("guest_hourly_limit"), 5)),
        # 0 is a real value here: it turns the per-guest active cap off.
        guest_max_active=max(0, _int_setting(telegram.get("guest_max_active"), 3)),
        guest_lookup_limit=max(1, _int_setting(telegram.get("guest_lookup_limit"), 60)),
        otel_enabled=bool(otel.get("enabled") or False),
        otel_endpoint=str(otel.get("endpoint") or "http://127.0.0.1:4317").strip(),
        otel_service_name=str(otel.get("service_name") or "plex-queue").strip()
        or "plex-queue",
        torznab=validate_torznab_config(
            search.get("torznab"),
            ssh_local_port=int(ssh.get("local_port") or 15884),
        ),
        opensubtitles=validate_opensubtitles_config(raw.get("opensubtitles")),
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


def _ssh_key(value) -> Path:
    text = str(value or "").strip()
    if not text:
        raise SystemExit("Set deluge.ssh.key_path in config.yaml to the plex-queue private key.")
    path = _expand(text)
    if path == Path(".") or str(path) in {"", "."}:
        raise SystemExit("deluge.ssh.key_path cannot be empty.")
    return path


def download_roots(config: Config) -> tuple[str, ...]:
    location = (config.deluge_download_location or "").replace("\\", "/").rstrip("/")
    if location:
        return (location,)
    return ("/home/ttt/Downloads",)


def _dirs(values, roots, kind: str) -> tuple[Path, ...]:
    if values:
        return tuple(_expand(item) for item in values)
    return general_dirs(roots, kind)
