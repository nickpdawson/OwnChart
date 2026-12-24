"""Outbound-destination guard for server-side fetches (SSRF).

Any URL the server fetches on behalf of a user or a remote document
(an EHR's FHIR base, its discovered OAuth endpoints, a FHIR
pagination `next` link, an attachment URL, an ICS feed) passes
through here first. A destination is allowed only when EVERY address
its host resolves to is globally routable.

Why every address: `socket.gethostbyname` returns one IPv4 address
and ignores AAAA records, so a host with a public A record and a
`::1` / `fd00::` AAAA record passed the old check and httpx could
then connect over IPv6 to the internal target. `getaddrinfo` returns
both families; one bad answer rejects the host.

IPv6 forms that embed an IPv4 address (`::ffff:10.0.0.1`,
6to4 `2002:0a00:0001::`, NAT64 `64:ff9b::10.0.0.1`) are judged by
the embedded IPv4 address. Teredo is rejected outright.

Residual risk, accepted: the check runs before httpx resolves the
host again to connect, so a DNS server that answers public first and
private second (rebinding with a zero TTL) can still win the race.
Closing that needs connect-time pinning in the HTTP transport.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import SplitResult, urlsplit

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

# Cloud metadata services. Link-local / ULA checks already cover
# both; pinned by value so a stdlib change can't silently drop them.
METADATA_IPS: frozenset[str] = frozenset({"169.254.169.254", "fd00:ec2::254"})

_NAT64_WKP = ipaddress.IPv6Network("64:ff9b::/96")


class UnsafeDestinationError(ValueError):
    """The URL or host is not an allowed outbound destination.

    `reason` is a short stable code (e.g. ``private_range``,
    ``loopback``, ``not_https``) that callers prefix with their own
    namespace for error messages and tests.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip in _NAT64_WKP:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def classify_ip(ip: IPAddress) -> str | None:
    """Return a rejection reason for `ip`, or None if it is public.

    The specific categories come first so error messages say
    "loopback" rather than the generic "not_global".
    """
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.teredo is not None:
            return "tunneled_address"
        inner = _embedded_ipv4(ip)
        if inner is not None:
            return classify_ip(inner)
        if ip.is_site_local:
            # fec0::/10: deprecated, but stdlib calls it global.
            return "site_local"
    if str(ip) in METADATA_IPS:
        return "metadata_service"
    if ip.is_loopback:
        return "loopback"
    if ip.is_link_local:
        return "link_local"
    if ip.is_multicast:
        return "multicast"
    if ip.is_unspecified:
        return "unspecified"
    if ip.is_reserved:
        return "reserved"
    if ip.is_private:
        return "private_range"
    if not ip.is_global:
        # CGNAT 100.64/10, documentation and benchmarking ranges, etc.
        return "not_global"
    return None


def _parse_ip(raw: str) -> IPAddress:
    # getaddrinfo can return scoped IPv6 literals ("fe80::1%eth0").
    return ipaddress.ip_address(raw.split("%", 1)[0])


def resolve_public_addresses(host: str, port: int | None = None) -> list[str]:
    """Resolve `host` and return its addresses if ALL are public.

    Raises UnsafeDestinationError if the host does not resolve or if
    any returned address is not globally routable. Blocking (DNS);
    async callers use `aresolve_public_addresses`.
    """
    if not host:
        raise UnsafeDestinationError("host_missing")
    try:
        literal: IPAddress | None = _parse_ip(host)
    except ValueError:
        literal = None
    if literal is not None:
        reason = classify_ip(literal)
        if reason:
            raise UnsafeDestinationError(reason)
        return [str(literal)]

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise UnsafeDestinationError("unresolvable") from None
    if not infos:
        raise UnsafeDestinationError("unresolvable")

    addresses: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        try:
            ip = _parse_ip(str(sockaddr[0]))
        except ValueError:
            raise UnsafeDestinationError("ip_unparseable") from None
        reason = classify_ip(ip)
        if reason:
            raise UnsafeDestinationError(reason)
        if str(ip) not in addresses:
            addresses.append(str(ip))
    return addresses


async def aresolve_public_addresses(host: str, port: int | None = None) -> list[str]:
    """`resolve_public_addresses` off the event loop."""
    return await asyncio.to_thread(resolve_public_addresses, host, port)


def effective_port(parts: SplitResult) -> int:
    """Port for a parsed URL, defaulted by scheme. Raises on a bad port."""
    try:
        port = parts.port
    except ValueError:
        raise UnsafeDestinationError("port_invalid") from None
    if port is not None:
        return port
    return 443 if parts.scheme.lower() == "https" else 80


def same_origin(a: str, b: str) -> bool:
    """True when `a` and `b` share scheme, host and effective port."""
    try:
        pa, pb = urlsplit(a.strip()), urlsplit(b.strip())
        return (
            pa.scheme.lower() == pb.scheme.lower()
            and bool(pa.hostname)
            and (pa.hostname or "").lower() == (pb.hostname or "").lower()
            and effective_port(pa) == effective_port(pb)
        )
    except (ValueError, UnsafeDestinationError):
        return False


@dataclass(frozen=True)
class PublicHttpsUrl:
    url: str
    host: str
    port: int
    addresses: list[str]


def _check_https_shape(url: str) -> tuple[SplitResult, str, int]:
    if not url or not isinstance(url, str):
        raise UnsafeDestinationError("url_empty")
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        raise UnsafeDestinationError("url_unparseable") from None
    if parts.scheme.lower() != "https":
        raise UnsafeDestinationError("not_https")
    if parts.username is not None or parts.password is not None:
        raise UnsafeDestinationError("userinfo_not_allowed")
    host = parts.hostname
    if not host:
        raise UnsafeDestinationError("host_missing")
    return parts, host, effective_port(parts)


def validate_public_https_url(url: str) -> PublicHttpsUrl:
    """Require an https URL, without userinfo, whose host resolves only
    to public addresses. Blocking; see `avalidate_public_https_url`."""
    _parts, host, port = _check_https_shape(url)
    addresses = resolve_public_addresses(host, port)
    return PublicHttpsUrl(url=url.strip(), host=host, port=port, addresses=addresses)


async def avalidate_public_https_url(url: str) -> PublicHttpsUrl:
    """`validate_public_https_url` off the event loop."""
    _parts, host, port = _check_https_shape(url)
    addresses = await aresolve_public_addresses(host, port)
    return PublicHttpsUrl(url=url.strip(), host=host, port=port, addresses=addresses)
