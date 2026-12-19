"""OpenSubtitles.com REST API v1 client (English sidecar downloads)."""

from __future__ import annotations

import ipaddress
import json
import logging
import socket
import ssl
import struct
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from plex_queue.config import OpenSubtitlesConfig

log = logging.getLogger(__name__)

_API_HOSTS = frozenset({
    "api.opensubtitles.com",
    "vip-api.opensubtitles.com",
})
_DOWNLOAD_HOST_SUFFIXES = (
    ".opensubtitles.com",
    ".opensubtitles.org",
)
_DEFAULT_BASE = "https://api.opensubtitles.com/api/v1"
# Sidecar .srt files are tiny; refuse multi-megabyte CDN bodies.
_MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class SubtitleHit:
    file_id: int
    language: str
    hearing_impaired: bool
    foreign_parts_only: bool
    ai_translated: bool
    download_count: int
    release: str


class OpenSubtitlesError(RuntimeError):
    """User-facing OpenSubtitles failure (no secrets)."""


class OpenSubtitlesClient:
    def __init__(self, config: OpenSubtitlesConfig, *, sleep=time.sleep):
        self.config = config
        self._sleep = sleep
        self._token: str | None = None
        self._base = _DEFAULT_BASE
        self.remaining_downloads: int | None = None
        self._last_request = 0.0

    def ensure_login(self) -> None:
        if not self.config.username:
            return
        if self._token:
            return
        body = self._request(
            "POST",
            "/login",
            payload={
                "username": self.config.username,
                "password": self.config.password,
            },
            auth=False,
        )
        token = str((body or {}).get("token") or "").strip()
        if not token:
            raise OpenSubtitlesError("OpenSubtitles login did not return a token.")
        base_host = str((body or {}).get("base_url") or "").strip().lower()
        if base_host:
            host = base_host.split("/")[0]
            if host not in _API_HOSTS:
                raise OpenSubtitlesError("OpenSubtitles returned an unexpected API host.")
            self._base = f"https://{host}/api/v1"
        self._token = token

    def search(
        self,
        *,
        languages: tuple[str, ...] | list[str],
        moviehash: str | None = None,
        query: str | None = None,
        year: int | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> list[SubtitleHit]:
        self.ensure_login()
        params: dict[str, str] = {
            "languages": ",".join(languages),
            "order_by": "download_count",
            "order_direction": "desc",
        }
        if moviehash:
            params["moviehash"] = moviehash
        if query:
            params["query"] = query
        if year is not None:
            params["year"] = str(year)
        if season is not None:
            params["season_number"] = str(season)
        if episode is not None:
            params["episode_number"] = str(episode)
        body = self._request("GET", "/subtitles", params=params)
        rows = (body or {}).get("data") or []
        hits: list[SubtitleHit] = []
        for row in rows:
            attrs = (row or {}).get("attributes") or {}
            files = attrs.get("files") or []
            if not files:
                continue
            try:
                file_id = int(files[0].get("file_id"))
            except (TypeError, ValueError, AttributeError):
                log.debug("opensubtitles.OpenSubtitlesClient.search: handled (TypeError, ValueError, AttributeError)", exc_info=True)
                continue
            lang = str(attrs.get("language") or "").strip().lower()
            hits.append(
                SubtitleHit(
                    file_id=file_id,
                    language=lang,
                    hearing_impaired=bool(attrs.get("hearing_impaired")),
                    foreign_parts_only=bool(attrs.get("foreign_parts_only")),
                    ai_translated=bool(attrs.get("ai_translated")),
                    download_count=int(attrs.get("download_count") or 0),
                    release=str(attrs.get("release") or files[0].get("file_name") or ""),
                )
            )
        return hits

    def download(self, file_id: int) -> bytes:
        self.ensure_login()
        body = self._request(
            "POST",
            "/download",
            payload={"file_id": int(file_id)},
            auth=True,
        )
        link = str((body or {}).get("link") or "").strip()
        remaining = (body or {}).get("remaining")
        if remaining is not None:
            try:
                self.remaining_downloads = int(remaining)
            except (TypeError, ValueError):
                log.debug("opensubtitles.OpenSubtitlesClient.download: handled (TypeError, ValueError)", exc_info=True)
                pass
        if not link:
            raise OpenSubtitlesError("OpenSubtitles download returned no link.")
        return self._download_bytes(link)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        payload: dict | None = None,
        auth: bool = True,
    ) -> dict:
        self._throttle()
        url = self._base + path
        if params:
            url = url + "?" + urllib.parse.urlencode(params)
        headers = {
            "Api-Key": self.config.api_key,
            "User-Agent": self.config.user_agent,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if auth and self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        try:
            return _https_json(
                method, url, headers=headers, data=data, allow_hosts=_API_HOSTS,
            )
        except urllib.error.HTTPError as exc:
            if int(exc.code) == 429:
                self._sleep(2.0)
                raise OpenSubtitlesError("OpenSubtitles rate limit hit; try again later.") from exc
            if int(exc.code) in {401, 403}:
                self._token = None
                raise OpenSubtitlesError("OpenSubtitles authentication failed.") from exc
            raise OpenSubtitlesError(f"OpenSubtitles request failed ({exc.code}).") from exc
        except urllib.error.URLError as exc:
            raise OpenSubtitlesError("OpenSubtitles network error.") from exc

    def _download_bytes(self, link: str) -> bytes:
        self._throttle()
        parsed = urllib.parse.urlparse(link)
        if parsed.scheme.lower() != "https":
            raise OpenSubtitlesError("OpenSubtitles download link must be https.")
        host = (parsed.hostname or "").strip().lower()
        if not _download_host_ok(host):
            raise OpenSubtitlesError("OpenSubtitles download host is not allowed.")
        # File CDN links are signed; do not forward long-lived API credentials.
        headers = {
            "User-Agent": self.config.user_agent,
            "Accept": "*/*",
        }
        try:
            return _https_bytes(
                "GET",
                link,
                headers=headers,
                allow_host_check=_download_host_ok,
                max_bytes=_MAX_DOWNLOAD_BYTES,
            )
        except urllib.error.HTTPError as exc:
            raise OpenSubtitlesError(f"OpenSubtitles file download failed ({exc.code}).") from exc
        except urllib.error.URLError as exc:
            detail = str(exc).casefold()
            # Permanent policy/path failures — not transient network blips.
            if (
                "size limit" in detail
                or "redirect" in detail
                or "not allowed" in detail
                or "private or special" in detail
            ):
                raise OpenSubtitlesError("OpenSubtitles file download rejected.") from exc
            raise OpenSubtitlesError("OpenSubtitles file download network error.") from exc

    def _throttle(self) -> None:
        # Free tier is roughly 1 req/s; keep a small gap between calls.
        gap = 1.05
        now = time.monotonic()
        wait = self._last_request + gap - now
        if wait > 0:
            self._sleep(wait)
        self._last_request = time.monotonic()


def pick_best(hits: list[SubtitleHit], languages: tuple[str, ...] | list[str]) -> SubtitleHit | None:
    """Prefer non-forced, non-HI English; fall back to HI if that is all we have."""
    wanted = {lang.lower() for lang in languages}
    matching = [hit for hit in hits if hit.language in wanted or not hit.language]
    if not matching:
        matching = list(hits)
    if not matching:
        return None
    non_forced = [hit for hit in matching if not hit.foreign_parts_only]
    pool = non_forced or matching
    clean = [
        hit for hit in pool
        if not hit.hearing_impaired and not hit.ai_translated
    ]
    ranked = clean or [hit for hit in pool if not hit.ai_translated] or pool
    ranked.sort(key=lambda hit: (-hit.download_count, hit.hearing_impaired, hit.ai_translated))
    return ranked[0]


def movie_hash(path: Path) -> str | None:
    """OpenSubtitles moviehash (size XOR first/last 64KiB as little-endian u64 hex)."""
    try:
        size = path.stat().st_size
    except OSError:
        log.warning("opensubtitles.movie_hash: handled OSError", exc_info=True)
        return None
    if size < 65536:
        return None
    try:
        with path.open("rb") as handle:
            head = handle.read(65536)
            handle.seek(max(0, size - 65536))
            tail = handle.read(65536)
    except OSError:
        log.warning("opensubtitles.movie_hash: handled OSError", exc_info=True)
        return None
    if len(head) < 65536 or len(tail) < 65536:
        return None
    value = size & 0xFFFFFFFFFFFFFFFF
    for offset in range(0, 65536, 8):
        chunk = struct.unpack_from("<Q", head, offset)[0]
        value = (value + chunk) & 0xFFFFFFFFFFFFFFFF
    for offset in range(0, 65536, 8):
        chunk = struct.unpack_from("<Q", tail, offset)[0]
        value = (value + chunk) & 0xFFFFFFFFFFFFFFFF
    return f"{value:016x}"


def _download_host_ok(host: str) -> bool:
    text = (host or "").strip().lower()
    if not text:
        return False
    if text in _API_HOSTS:
        return True
    return any(text == suffix[1:] or text.endswith(suffix) for suffix in _DOWNLOAD_HOST_SUFFIXES)


def _https_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    data: bytes | None,
    allow_hosts: frozenset[str],
) -> dict:
    raw = _https_bytes(
        method,
        url,
        headers=headers,
        data=data,
        allow_hosts=allow_hosts,
    )
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise urllib.error.URLError("OpenSubtitles returned non-JSON") from exc
    if not isinstance(parsed, dict):
        raise urllib.error.URLError("OpenSubtitles JSON root must be an object")
    return parsed


def _https_bytes(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    data: bytes | None = None,
    allow_hosts: frozenset[str] | None = None,
    allow_host_check=None,
    max_bytes: int | None = None,
) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https":
        raise urllib.error.URLError("OpenSubtitles requires https")
    host = (parsed.hostname or "").strip().lower()
    if allow_hosts is not None and host not in allow_hosts:
        raise urllib.error.URLError(f"OpenSubtitles host not allowed: {host}")
    if allow_host_check is not None and not allow_host_check(host):
        raise urllib.error.URLError(f"OpenSubtitles host not allowed: {host}")
    port = parsed.port or 443
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    ip = _pinned_public_ip(host, port)
    context = ssl.create_default_context()
    conn = _PinnedHTTPSConnection(host, ip, port, timeout=30, context=context)
    try:
        conn.request(method, path, body=data, headers={**headers, "Host": host})
        response = conn.getresponse()
        try:
            status = int(response.status)
            if 300 <= status < 400:
                raise urllib.error.URLError(
                    f"OpenSubtitles redirected ({status}); redirects are blocked"
                )
            limit = max_bytes if max_bytes is not None else _MAX_DOWNLOAD_BYTES
            body = response.read(limit + 1)
            if status >= 400:
                raise urllib.error.HTTPError(
                    url, status, response.reason, response.headers, None,
                )
            if len(body) > limit:
                raise urllib.error.URLError("OpenSubtitles response exceeds size limit")
            return body
        finally:
            response.close()
    except (TimeoutError, OSError, ssl.SSLError) as exc:
        raise urllib.error.URLError(str(exc)) from exc
    finally:
        conn.close()


class _PinnedHTTPSConnection:
    """Minimal pinned HTTPS client (SNI hostname, dial validated public IP)."""

    def __init__(self, host: str, ip: str, port: int, timeout, context):
        import http.client

        self._conn = http.client.HTTPSConnection(
            host, port, timeout=timeout, context=context,
        )
        self._pin_ip = ip
        self.port = port
        self.host = host
        self.timeout = timeout
        self._context = context

    def request(self, method, path, body=None, headers=None):
        # Patch connect to dial the pinned IP.
        original = self._conn.connect

        def connect():
            raw = socket.create_connection((self._pin_ip, self.port), self.timeout)
            self._conn.sock = self._context.wrap_socket(
                raw, server_hostname=self.host,
            )

        self._conn.connect = connect  # type: ignore[method-assign]
        try:
            self._conn.request(method, path, body=body, headers=headers or {})
        finally:
            self._conn.connect = original  # type: ignore[method-assign]

    def getresponse(self):
        return self._conn.getresponse()

    def close(self) -> None:
        self._conn.close()


def _pinned_public_ip(host: str, port: int) -> str:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        log.debug("opensubtitles._pinned_public_ip: handled ValueError", exc_info=True)
        ip = None
    if ip is not None:
        _reject_special(ip, host)
        return str(ip)
    try:
        answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise urllib.error.URLError(f"OpenSubtitles host could not be resolved: {host}") from exc
    for entry in answers:
        address = entry[4][0]
        try:
            candidate = ipaddress.ip_address(address)
        except ValueError:
            log.debug("opensubtitles._pinned_public_ip: handled ValueError", exc_info=True)
            continue
        _reject_special(candidate, f"{host} -> {address}")
        return address
    raise urllib.error.URLError(f"OpenSubtitles host could not be resolved: {host}")


def _reject_special(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, detail: str) -> None:
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        raise urllib.error.URLError(
            f"OpenSubtitles must not target a private or special IP: {detail}"
        )
