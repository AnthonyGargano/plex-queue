"""Resolve a public hostname, including when a VPN rewrites answers to private IPs.

NordVPN (and similar clients) can answer DNS for public names with addresses in
``10.0.0.0/8``. The HTTPS fetch still has to dial a real public address, so a
private system answer is checked again over DNS-over-HTTPS pinned to Cloudflare.
Literal private IPs and names that are private on the public internet stay refused.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import socket
import ssl
import urllib.parse

log = logging.getLogger(__name__)

# Dial these addresses directly so the DoH lookup does not depend on VPN DNS.
_DOH_SERVERS = ("1.1.1.1", "1.0.0.1")
_DOH_SNI = "cloudflare-dns.com"
_DOH_TIMEOUT = 5
_DOH_MAX_BYTES = 64 * 1024
# Python does not mark CGNAT as private, but Tailscale and carrier NAT live here.
_CGNAT = ipaddress.ip_network("100.64.0.0/10")


class PublicDnsError(Exception):
    """Hostname could not be resolved to a public address."""


def is_special_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
        or (ip.version == 4 and ip in _CGNAT)
    )


def resolve_public_ip(host: str, port: int = 443) -> str:
    """Return one public IP for ``host``.

    Uses the system resolver when every answer is public. If the system
    resolver returns a private or special address, asks DNS-over-HTTPS and
    uses a public answer from there. Raises ``PublicDnsError`` when no public
    address can be confirmed.
    """
    try:
        answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise PublicDnsError(f"host could not be resolved: {host}") from exc
    system_ips = _parse_answers(answers)
    if not system_ips:
        raise PublicDnsError(f"host could not be resolved: {host}")
    public = [ip for ip in system_ips if not is_special_ip(ip)]
    special = [ip for ip in system_ips if is_special_ip(ip)]
    if public and not special:
        return str(_prefer_ipv4(public))
    # A VPN or interceptor answered with a private address. Confirm the name
    # is public on the internet before dialing that public address.
    confirmed, lookup_ok = _doh_public_addresses(host)
    if confirmed:
        log.info(
            "system DNS for %s returned a private address; using public DNS-over-HTTPS",
            host,
        )
        return _prefer_ipv4_text(confirmed)
    if not lookup_ok:
        raise PublicDnsError(f"host could not be resolved: {host}")
    detail = special[0] if special else system_ips[0]
    raise PublicDnsError(f"must not target a private or special IP: {host} -> {detail}")


def _prefer_ipv4(
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address],
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    for ip in addresses:
        if ip.version == 4:
            return ip
    return addresses[0]


def _prefer_ipv4_text(addresses: list[str]) -> str:
    parsed = [ipaddress.ip_address(item) for item in addresses]
    return str(_prefer_ipv4(parsed))


def _parse_answers(answers) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    found: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    seen: set[str] = set()
    for entry in answers:
        address = entry[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            log.debug("public_dns._parse_answers: handled ValueError", exc_info=True)
            continue
        text = str(ip)
        if text in seen:
            continue
        seen.add(text)
        found.append(ip)
    return found


def _doh_public_addresses(host: str) -> tuple[list[str], bool]:
    """Return public DoH answers and whether any lookup completed.

    IPv4 is preferred. AAAA is used only after every A lookup completed and
    returned no public address, so a timeout cannot pin an IPv6 address the
    VPN path may not reach.
    """
    ipv4, ipv4_ok = _doh_family(host, "A")
    if ipv4 or not ipv4_ok:
        return ipv4, ipv4_ok
    return _doh_family(host, "AAAA")


def _doh_family(host: str, record_type: str) -> tuple[list[str], bool]:
    completed = False
    for server in _DOH_SERVERS:
        answer = _doh_query(server, host, record_type)
        if answer is None:
            continue
        completed = True
        if answer:
            return answer, True
    return [], completed


def _doh_query(server: str, host: str, record_type: str) -> list[str] | None:
    query = urllib.parse.urlencode({"name": host, "type": record_type})
    context = ssl.create_default_context()
    conn = _DohHTTPSConnection(server, timeout=_DOH_TIMEOUT, context=context)
    try:
        conn.request(
            "GET",
            f"/dns-query?{query}",
            headers={
                "Host": _DOH_SNI,
                "Accept": "application/dns-json",
                "User-Agent": "plex-queue",
            },
        )
        response = conn.getresponse()
        try:
            if int(response.status) != 200:
                return None
            raw = response.read(_DOH_MAX_BYTES + 1)
        finally:
            response.close()
    except (OSError, ssl.SSLError, http.client.HTTPException):
        log.debug("public_dns._doh_query: handled DoH failure", exc_info=True)
        return None
    finally:
        conn.close()
    if len(raw) > _DOH_MAX_BYTES:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        log.debug("public_dns._doh_query: handled bad DoH body", exc_info=True)
        return None
    if not isinstance(payload, dict):
        return None
    try:
        status = int(payload.get("Status") or 0)
        answers = payload.get("Answer") or []
        if not isinstance(answers, list):
            return None
    except (TypeError, ValueError):
        return None
    # NXDOMAIN is a completed lookup with no address. SERVFAIL and the rest
    # are transport-style failures so a VPN intercept cannot look "confirmed".
    if status == 3:
        return []
    if status != 0:
        return None
    public: list[str] = []
    for answer in answers:
        if not isinstance(answer, dict):
            continue
        try:
            record_type = int(answer.get("type") or 0)
        except (TypeError, ValueError):
            continue
        if record_type not in {1, 28}:
            continue
        data = str(answer.get("data") or "").strip()
        try:
            ip = ipaddress.ip_address(data)
        except ValueError:
            continue
        if is_special_ip(ip):
            continue
        public.append(str(ip))
    return public


class _DohHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to a DoH IP, with SNI set to Cloudflare's DNS name."""

    def connect(self) -> None:
        raw = socket.create_connection((self.host, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=_DOH_SNI)
