from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from plex_queue.cache import TtlCache
from plex_queue.config import TorznabConfig, validate_search_endpoint
from plex_queue.models import Hit
from plex_queue.place import cleaned_title
from plex_queue.identity import MATCH, release_identity
from plex_queue.titles import (
    franchise_match,
    is_adult_release,
    parse_request,
    phrase_match,
    tokenize,
)

log = logging.getLogger(__name__)

TRACKER = "udp://tracker.opentrackr.org:1337/announce"
EMPTY_HASH = "0" * 40
_HITS_CACHE: TtlCache[list[Hit]] = TtlCache(900)


def related_hits(query: str, hits: list[Hit]) -> list[Hit]:
    """Title, season, and episode matches, without TV series-year identity."""
    request = parse_request(query)
    if not request.tokens:
        return []
    # Keep adult torrents out of normal title matches (Plex library queue).
    query_is_adult = is_adult_release(query)
    matched = []
    for hit in hits:
        if is_adult_release(hit.name) and not query_is_adult:
            continue
        # Clean release tags/groups/site prefixes so short titles still match
        # scene names like "The.Boy.2016.1080p.BluRay.x264.DTS-JYK".
        hit_words = tokenize(cleaned_title(hit.name) or hit.name)
        hit_parsed = parse_request(hit.name)
        # When the request names a year, require the same year on the hit.
        # Yearless scene names must not fill "Alien 1979".
        if (
            request.year
            and request.season is None
            and hit_parsed.year != request.year
        ):
            continue
        if request.season is not None:
            if hit_parsed.season != request.season:
                continue
            if (
                request.episode is not None
                and hit_parsed.episode is not None
                and hit_parsed.episode != request.episode
            ):
                continue
            # Episode names and release groups trail the show title; allow that
            # for season/episode requests (packs still match as a prefix).
            if not franchise_match(request.tokens, hit_words):
                continue
            matched.append(hit)
            continue
        if phrase_match(request.tokens, hit_words):
            matched.append(hit)
    return matched


def matching_hits(query: str, hits: list[Hit]) -> list[Hit]:
    """Keep title matches that confirm the requested series when a year is named."""
    request = parse_request(query)
    related = related_hits(query, hits)
    tv = request.season is not None or request.kind == "show"
    if not request.year or not tv:
        return related
    return [
        hit for hit in related
        if release_identity(
            request.year, hit.name,
            provider_imdb=getattr(hit, "imdb_id", None),
            request_imdb=request.imdb_id,
        ) == MATCH
    ]


def dedupe_hits(hits: list[Hit]) -> list[Hit]:
    """Keep the first hit for each info-hash, preserving provider order."""
    seen: set[str] = set()
    unique: list[Hit] = []
    for hit in hits:
        digest = str(hit.info_hash or "").lower()
        if not digest or digest in seen:
            continue
        seen.add(digest)
        unique.append(hit)
    return unique


def magnet_uri(hit: Hit) -> str:
    name = urllib.parse.quote(hit.name, safe="")
    tracker = urllib.parse.quote(TRACKER, safe="")
    return f"magnet:?xt=urn:btih:{hit.info_hash}&dn={name}&tr={tracker}"


def search_hits(
    query: str,
    endpoint: str,
    *,
    torznab: TorznabConfig | None = None,
    match_as: str | None = None,
    ensure_tunnel: Callable[[], None] | None = None,
    timeout: int = 30,
) -> list[Hit]:
    """Prefer Torznab (VM aggregator) when configured; fall back to ApiBay."""
    if torznab is not None:
        try:
            if ensure_tunnel is not None:
                ensure_tunnel()
            from plex_queue.torznab import fetch_torznab_hits

            hits = fetch_torznab_hits(
                query, torznab, timeout=timeout, match_as=match_as,
            )
            if hits:
                return hits
        except Exception:
            # Never log the Torznab URL query string (contains api_key).
            log.warning("torznab search failed; falling back to search.endpoint")
    return fetch_hits(query, endpoint, timeout=timeout, match_as=match_as)


def fetch_hits(
    query: str,
    endpoint: str,
    timeout: int = 30,
    *,
    match_as: str | None = None,
) -> list[Hit]:
    """Fetch torrents for ``query``, then keep hits matching ``match_as`` or ``query``.

    Season fills pass the bare show title as ``query`` (larger index page) and
    ``match_as=\"Show S04\"`` so episode releases are not dropped by a narrow API
    search string.
    """
    filter_query = match_as or query
    cache_key = (
        endpoint,
        " ".join(query.lower().split()),
        " ".join(filter_query.lower().split()),
    )
    cached = _HITS_CACHE.get(cache_key)
    if cached is not None:
        return list(cached)
    # Re-check + resolve once; connect to that IP (DNS rebinding resistant).
    safe_endpoint = validate_search_endpoint(endpoint, resolve=True)
    url = safe_endpoint + "?" + urllib.parse.urlencode({"q": query})
    # Call the underscored name so tests can monkeypatch it without DNS.
    rows = _https_get_json_pinned(url, timeout=timeout)
    hits = []
    for row in rows:
        info_hash = str(row.get("info_hash") or "")
        if not info_hash or info_hash == EMPTY_HASH or str(row.get("id")) == "0":
            continue
        hits.append(
            Hit(
                name=str(row.get("name") or info_hash),
                info_hash=info_hash.lower(),
                seeders=int(row.get("seeders") or 0),
                size=int(row.get("size") or 0),
            )
        )
    matched = related_hits(filter_query, hits)
    # Do not cache empty results: a transient empty API reply must not block
    # queuing for the full TTL.
    if matched:
        _HITS_CACHE.set(cache_key, matched)
    return list(matched)


def https_get_json_pinned(url: str, timeout: int = 30, *, label: str = "https"):
    """GET HTTPS JSON by connecting to a once-resolved public IP (SNI = hostname)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https":
        raise urllib.error.URLError(f"{label} fetch requires https")
    host = parsed.hostname
    if not host:
        raise urllib.error.URLError(f"{label} fetch missing host")
    port = parsed.port or 443
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    ip = _pinned_public_ip(host, port, label=label)
    context = ssl.create_default_context()
    conn = _PinnedHTTPSConnection(host, ip, port, timeout=timeout, context=context)
    try:
        conn.request(
            "GET",
            path,
            headers={"Host": host, "User-Agent": "plex-queue", "Accept": "application/json"},
        )
        response = conn.getresponse()
        try:
            if 300 <= int(response.status) < 400:
                raise urllib.error.URLError(
                    f"{label} redirected ({response.status}); redirects are blocked"
                )
            if int(response.status) >= 400:
                raise urllib.error.HTTPError(
                    url, response.status, response.reason, response.headers, None
                )
            return json.loads(response.read().decode("utf-8"))
        finally:
            response.close()
    except (TimeoutError, OSError, ssl.SSLError) as exc:
        raise urllib.error.URLError(str(exc)) from exc
    finally:
        conn.close()


# Private alias so unit tests can monkeypatch without hitting real DNS.
_https_get_json_pinned = https_get_json_pinned


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that dials a pre-validated IP while keeping SNI hostname."""

    def __init__(self, host: str, ip: str, port: int, timeout, context):
        super().__init__(host, port, timeout=timeout, context=context)
        self._pin_ip = ip

    def connect(self) -> None:
        raw = socket.create_connection((self._pin_ip, self.port), self.timeout)
        server_hostname = self.host if self._context else None
        self.sock = self._context.wrap_socket(raw, server_hostname=server_hostname)


def _pinned_public_ip(host: str, port: int, *, label: str = "https") -> str:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        log.debug("search._pinned_public_ip: handled ValueError", exc_info=True)
        ip = None
    if ip is not None:
        _reject_special(ip, host, label=label)
        return str(ip)
    from plex_queue.public_dns import PublicDnsError, resolve_public_ip

    try:
        return resolve_public_ip(host, port)
    except PublicDnsError as exc:
        raise urllib.error.URLError(f"{label} {exc}") from exc


def _reject_special(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address, detail: str, *, label: str = "https",
) -> None:
    from plex_queue.public_dns import is_special_ip

    if is_special_ip(ip):
        raise urllib.error.URLError(
            f"{label} must not target a private or special IP: {detail}"
        )
