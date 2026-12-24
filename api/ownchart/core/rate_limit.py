"""Redis-backed fixed-window rate limiter for credential endpoints.

HIGH-7 (Lapland tenant launch gate). Before this, ``/api/auth/login``,
``/api/auth/device/pair``, ``/api/auth/register`` and the unauthenticated
``/api/invitations/preview`` had NO throttle — a bot could grind
passwords or enumerate invite tokens at line rate. This module adds a
small fixed-window limiter:

  - **Backend:** Redis (shared with arq via ``settings.redis_url``) so
    the counter holds across api worker processes. When Redis is
    unreachable we fall back to an in-process counter — correct for
    single-process dev, best-effort in prod (the fallback is logged).
  - **Windowing:** fixed window. ``key`` is
    ``ratelimit:{bucket}:{identifier}:{window_start}``; we ``INCR`` and,
    on the first hit of a window, ``EXPIRE`` it. The Nth+1 hit inside a
    window is rejected.
  - **Dimensions:** every protected endpoint throttles per client IP.
    Endpoints with a natural subject (login/pair/register → email) ALSO
    throttle per identifier so one IP can't lock out one account and
    one account can't be sprayed from many IPs undetected.

The route layer calls :func:`enforce_rate_limit`, which raises a 429
with a ``Retry-After`` header when any dimension is over its limit.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
import socket
import time
from dataclasses import dataclass

from fastapi import HTTPException, Request, status

from ..core.app_config import get_app_config
from ..core.config import get_settings
from ..core.logger import get_logger

log = get_logger("ownchart.core.rate_limit")


# ---------------------------------------------------------------------------
# Pure-function core (testable without Redis or FastAPI)


def window_start(now: float, window_seconds: int) -> int:
    """Start (unix seconds) of the fixed window containing ``now``."""
    return int(now // window_seconds) * window_seconds


def retry_after_seconds(now: float, window_seconds: int) -> int:
    """Seconds until the current window rolls over. Always >= 1."""
    resets_at = window_start(now, window_seconds) + window_seconds
    return max(1, int(resets_at - now + 0.999))


# Used only when settings carry no session secret (test doubles). Real
# processes always have one, so every api worker derives the same keys.
_FALLBACK_KEY_SECRET = secrets.token_bytes(32)


def _key_secret() -> bytes:
    secret = getattr(get_settings(), "session_secret", None)
    value = secret.get_secret_value() if secret is not None else ""
    return value.encode("utf-8") if value else _FALLBACK_KEY_SECRET


def counter_key(bucket: str, identifier: str, now: float, window_seconds: int) -> str:
    """The Redis / in-process key for one (bucket, identifier, window).

    The identifier (an email address or client IP) is HMAC'd: Redis keeps
    an append-only file on disk (P1-6), and that file must not become a
    list of who tried to sign in. Same identifier, same key, so counting
    is unchanged.
    """
    # Keyed with the session secret: a plain hash of an IPv4 address or a
    # common email could be reversed by brute force from the file.
    digest = hmac.new(_key_secret(), identifier.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"ratelimit:{bucket}:{digest}:{window_start(now, window_seconds)}"


@dataclass(frozen=True)
class RateVerdict:
    allowed: bool
    retry_after: int  # seconds; 0 when allowed
    # True when this hit is the one that crossed the limit (count ==
    # max_attempts + 1) in its window.
    first_in_window: bool = False


# ---------------------------------------------------------------------------
# Backends


class _InProcessBackend:
    """Fixed-window counter in a plain dict. Single-process only.

    Used as the dev default and the fallback when Redis is down. Prunes
    keys whose window has fully elapsed so the dict can't grow without
    bound under sustained traffic.
    """

    def __init__(self) -> None:
        # key -> (count, window_expiry_epoch)
        self._hits: dict[str, tuple[int, float]] = {}

    async def hit(self, key: str, window_seconds: int, now: float) -> int:
        self._prune(now)
        count, expiry = self._hits.get(key, (0, now + window_seconds))
        count += 1
        self._hits[key] = (count, expiry)
        return count

    def _prune(self, now: float) -> None:
        expired = [k for k, (_, exp) in self._hits.items() if exp <= now]
        for k in expired:
            self._hits.pop(k, None)


class _RedisBackend:
    """Fixed-window counter in Redis via INCR + EXPIRE."""

    def __init__(self, client) -> None:  # redis.asyncio.Redis
        self._client = client

    async def hit(self, key: str, window_seconds: int, now: float) -> int:
        # INCR returns the post-increment value. On the first hit of a
        # window (value == 1) set the TTL so the key self-cleans.
        count = await self._client.incr(key)
        if count == 1:
            await self._client.expire(key, window_seconds)
        return int(count)


# ---------------------------------------------------------------------------
# Limiter


class RateLimiter:
    """Fixed-window limiter with a Redis backend + in-process fallback.

    ``check`` increments the counter for a single (bucket, identifier)
    pair and returns a :class:`RateVerdict`. ``check_all`` runs several
    dimensions and returns the most-restrictive verdict — the IP is
    over OR the identifier is over ⇒ blocked.
    """

    def __init__(self) -> None:
        self._inproc = _InProcessBackend()
        self._redis_backend: _RedisBackend | None = None
        self._redis_disabled = False

    async def _backend(self):
        s = get_settings()
        if self._redis_disabled:
            return self._inproc
        if self._redis_backend is not None:
            return self._redis_backend
        try:
            import redis.asyncio as aioredis

            client = aioredis.from_url(
                s.redis_url, encoding="utf-8", decode_responses=True,
            )
            # Cheap liveness probe so a dead Redis degrades immediately
            # to the in-process fallback instead of erroring per request.
            await client.ping()
            self._redis_backend = _RedisBackend(client)
            return self._redis_backend
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "rate_limit_redis_unavailable",
                error=f"{type(exc).__name__}: {exc}",
            )
            self._redis_disabled = True
            return self._inproc

    async def check(
        self,
        *,
        bucket: str,
        identifier: str,
        max_attempts: int,
        window_seconds: int,
        now: float | None = None,
    ) -> RateVerdict:
        now = time.time() if now is None else now
        backend = await self._backend()
        key = counter_key(bucket, identifier, now, window_seconds)
        try:
            count = await backend.hit(key, window_seconds, now)
        except Exception as exc:  # noqa: BLE001
            # A backend error must never take down the endpoint it
            # protects — fail OPEN but loud. (A hard-fail-closed limiter
            # would be a DoS lever of its own.)
            log.warning(
                "rate_limit_backend_error",
                bucket=bucket, error=f"{type(exc).__name__}: {exc}",
            )
            return RateVerdict(allowed=True, retry_after=0)
        if count > max_attempts:
            return RateVerdict(
                allowed=False,
                retry_after=retry_after_seconds(now, window_seconds),
                first_in_window=count == max_attempts + 1,
            )
        return RateVerdict(allowed=True, retry_after=0)

    async def check_all(
        self,
        *,
        bucket: str,
        identifiers: list[str],
        max_attempts: int,
        window_seconds: int,
        now: float | None = None,
    ) -> RateVerdict:
        now = time.time() if now is None else now
        worst = RateVerdict(allowed=True, retry_after=0)
        for ident in identifiers:
            v = await self.check(
                bucket=bucket,
                identifier=ident,
                max_attempts=max_attempts,
                window_seconds=window_seconds,
                now=now,
            )
            if not v.allowed and (
                worst.allowed
                or v.retry_after > worst.retry_after
                or (v.retry_after == worst.retry_after and v.first_in_window)
            ):
                worst = v
        return worst


# Module-level singleton — one limiter per api process, sharing the
# Redis pool and the in-process fallback dict across all endpoints.
_limiter = RateLimiter()


def get_rate_limiter() -> RateLimiter:
    return _limiter


# ---------------------------------------------------------------------------
# Trusted-proxy client-IP resolution (P1-8a, ownchart#115)
#
# The old code took X-Forwarded-For's LEFTMOST value unconditionally, which
# is attacker-controlled: any client can send `X-Forwarded-For: 1.2.3.4` and
# evade a per-IP limit. The rule now is: only believe forwarded headers when
# the direct socket peer is a trusted hop; otherwise use the peer verbatim
# and ignore the headers entirely.
#
# In the compose stack the api's socket peer is always the web container
# (browsers reach /api/* through Next's same-origin rewrite), so an
# untrusted web hop collapsed every browser into one per-IP bucket: ten bad
# logins from anyone locked everyone out. Compose now names that hop with
# OWNCHART_TRUSTED_WEB_HOST=web, resolved here with a short cache.
#
# CF-Connecting-IP is a single client-chosen header unless the request
# really came through Cloudflare. It is honored only when the hop that
# handed the request to the trusted chain is inside
# ``server.cloudflare_proxy_cidrs``; nothing trusts it by default.


def _parse_networks(cidrs: list[str]) -> list:
    """Parse a trusted-proxy allowlist into ip_network objects. Tolerant —
    a malformed entry is skipped (never a crash, never a silent trust-all)."""
    nets = []
    for raw in cidrs:
        entry = (raw or "").strip()
        if not entry:
            continue
        try:
            nets.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            log.warning("rate_limit_bad_trusted_proxy", value=entry[:64])
    return nets


def _normalize_ip(value: str) -> str | None:
    """Canonical text form of an IP, or None. IPv4-mapped IPv6 (Node reports
    socket peers as ``::ffff:203.0.113.7``) folds to plain IPv4 so one client
    lands in one bucket whichever form a hop wrote."""
    try:
        addr = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return str(addr.ipv4_mapped)
    return str(addr)


def _ip_in_networks(ip_str: str, networks: list) -> bool:
    norm = _normalize_ip(ip_str)
    if norm is None:
        return False
    addr = ipaddress.ip_address(norm)
    return any(addr in net for net in networks)


def extract_client_ip(
    *,
    peer: str | None,
    xff: str | None,
    cf_connecting_ip: str | None,
    trusted_cidrs: list[str],
    cloudflare_cidrs: list[str] | None = None,
) -> str:
    """Resolve the real client IP under a trusted-proxy model. Pure.

    - No socket peer at all → ``"unknown"`` (a bounded shared bucket, never
      a bypass).
    - Peer is NOT trusted → return the peer; forwarded headers are
      attacker-controlled and are ignored.
    - Peer IS trusted → walk ``X-Forwarded-For`` right-to-left, skipping
      hops that are themselves trusted, to the first hop that is not. That
      hop handed the request to our chain:
        * if it is inside ``cloudflare_cidrs`` and ``CF-Connecting-IP`` is a
          valid IP, Cloudflare vouches for the client: return that header;
        * otherwise return the hop itself.
      Every hop trusted (or no usable XFF) → the peer.
    """
    if not peer:
        return "unknown"
    networks = _parse_networks(trusted_cidrs)
    peer_norm = _normalize_ip(peer) or peer.strip()
    if not _ip_in_networks(peer_norm, networks):
        # Direct client (or an unconfigured proxy) — trust only the peer.
        return peer_norm[:64]

    handing_hop: str | None = None
    if xff:
        hops = [h.strip() for h in xff.split(",") if h.strip()]
        for hop in reversed(hops):
            norm = _normalize_ip(hop)
            if norm is None:
                continue
            if not _ip_in_networks(norm, networks):
                handing_hop = norm
                break

    if handing_hop is None:
        # Every forwarded hop was itself trusted (or absent/invalid) — the
        # most honest remaining signal is the peer.
        return peer_norm[:64]

    cf_networks = _parse_networks(cloudflare_cidrs or [])
    if cf_connecting_ip and cf_networks and _ip_in_networks(handing_hop, cf_networks):
        cf = _normalize_ip(cf_connecting_ip)
        if cf is not None:
            return cf[:64]
    return handing_hop[:64]


# host name -> (resolved CIDRs, expiry epoch). Container IPs change when the
# web container is recreated; 30 s bounds how long a stale entry lingers.
_HOST_CACHE: dict[str, tuple[list[str], float]] = {}
_HOST_CACHE_TTL_SECONDS = 30.0


def _resolve_trusted_host(host: str, *, now: float | None = None) -> list[str]:
    """Resolve a trusted proxy host name (e.g. the compose ``web`` service)
    to /32 or /128 entries. A failed lookup is cached too, as an empty list,
    so an unresolvable name costs one lookup per TTL rather than one per
    request, and never trusts anything."""
    now = time.time() if now is None else now
    cached = _HOST_CACHE.get(host)
    if cached is not None and cached[1] > now:
        return cached[0]
    entries: list[str] = []
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        for info in infos:
            norm = _normalize_ip(str(info[4][0]))
            if norm is not None:
                entry = f"{norm}/{32 if ':' not in norm else 128}"
                if entry not in entries:
                    entries.append(entry)
    except OSError as exc:
        log.warning(
            "rate_limit_trusted_host_unresolved",
            host=host[:64], error=f"{type(exc).__name__}: {exc}",
        )
    _HOST_CACHE[host] = (entries, now + _HOST_CACHE_TTL_SECONDS)
    return entries


def _trusted_cidrs() -> list[str]:
    cidrs = list(get_app_config().server.trusted_proxies)
    web_host = (getattr(get_settings(), "trusted_web_host", "") or "").strip()
    if web_host:
        cidrs.extend(_resolve_trusted_host(web_host))
    return cidrs


def client_ip(request: Request) -> str:
    """Best-effort real client IP for rate-limit bucketing. Never raises —
    an unknown IP collapses to a shared ``"unknown"`` bucket rather than
    bypassing the limit. See :func:`extract_client_ip` for the trust rule."""
    try:
        peer = request.client.host if request.client else None
        return extract_client_ip(
            peer=peer,
            xff=request.headers.get("x-forwarded-for"),
            cf_connecting_ip=request.headers.get("cf-connecting-ip"),
            trusted_cidrs=_trusted_cidrs(),
            cloudflare_cidrs=list(get_app_config().server.cloudflare_proxy_cidrs),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("rate_limit_client_ip_error", error=f"{type(exc).__name__}: {exc}")
        return "unknown"


def rate_limit_ip(ip: str) -> str:
    """The per-IP bucket key for an address. IPv6 clients are bucketed by
    /64: one subscriber usually holds a whole /64, so per-/128 buckets would
    give a single host 2^64 fresh limits."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(addr, ipaddress.IPv6Address):
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return ip


class RateLimited(HTTPException):
    """The 429 raised by :func:`enforce_rate_limit`.

    ``first_in_window`` is True only for the request that first crossed the
    limit in its window, so a route can write one audit row per lockout
    instead of one per rejected request (a flood of 429s must stay cheap).
    """

    def __init__(self, *, retry_after: int, first_in_window: bool) -> None:
        super().__init__(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "rate_limited",
                "message": (
                    "Too many attempts. Wait a moment and try again."
                ),
            },
            headers={"Retry-After": str(retry_after)},
        )
        self.first_in_window = first_in_window


async def enforce_rate_limit(
    request: Request,
    *,
    bucket: str,
    max_attempts: int,
    window_seconds: int,
    identifier: str | None = None,
) -> None:
    """Throttle a request per client IP (+ optional identifier).

    No-op when ``settings.rate_limit_enabled`` is False. Raises
    ``429`` with a ``Retry-After`` header when either dimension is over
    its window limit.
    """
    s = get_settings()
    if not s.rate_limit_enabled:
        return
    identifiers = [f"ip:{rate_limit_ip(client_ip(request))}"]
    if identifier:
        identifiers.append(f"id:{identifier.strip().lower()[:200]}")
    verdict = await get_rate_limiter().check_all(
        bucket=bucket,
        identifiers=identifiers,
        max_attempts=max_attempts,
        window_seconds=window_seconds,
    )
    if not verdict.allowed:
        raise RateLimited(
            retry_after=verdict.retry_after,
            first_in_window=verdict.first_in_window,
        )


async def enforce_demo_ai_budget(
    request: Request,
    *,
    bucket: str = "demo_ai",
) -> None:
    """Cap cost-bearing AI calls on the shared PUBLIC DEMO (G-1).

    No-op outside demo mode. G-1 enables Ask + Episode Intelligence on
    the shared ``demo@ownchart.me`` account so App Store reviewers can
    exercise the assistant; that points anonymous public-demo traffic at
    a real, billed LLM. Without a budget a curl loop could run up the
    operator's Anthropic bill. This enforces a small per-visitor-session
    daily cap AND a looser per-source-IP daily cap, layered ON TOP OF the
    Wave B auth limiter using the same fixed-window backend (86400s
    window). Not gated by ``rate_limit_enabled`` — this is a demo cost
    guard, not the credential-spray throttle, and must hold whenever the
    demo is public.

    Enforced BEFORE the LLM call so an over-budget request costs nothing.
    Raises ``429`` with a friendly, demo-aware message + ``Retry-After``
    when the visitor session OR the source IP is over its rolling-day cap.
    """
    s = get_settings()
    if not s.demo_mode:
        return
    # Local import to avoid any import-time coupling between the two
    # core modules; demo_session only depends on config, so this is
    # cycle-free either way.
    from .demo_session import get_demo_session_id

    window = s.demo_ai_window_seconds
    limiter = get_rate_limiter()
    sid = get_demo_session_id(request)
    # A visitor with no cookie yet collapses to one shared "nosession"
    # bucket — bounded, not a bypass. The DemoSession middleware issues a
    # cookie on the way out, so the visitor's *next* call is per-session.
    session_ident = f"sess:{sid or 'nosession'}"
    # Checked in order, stopping at the first refusal: a request one bucket
    # already refused must not count against the next. Otherwise one client
    # hammering a spent session would use up the global cap for everyone.
    # Session cookies are free to rotate and client IPs are no longer one
    # shared bucket (ownchart#115), so "global" is the ceiling on total
    # demo spend per day.
    dimensions = (
        (session_ident, s.demo_ai_daily_cap_per_session),
        (f"ip:{rate_limit_ip(client_ip(request))}", s.demo_ai_daily_cap_per_ip),
        ("global", s.demo_ai_daily_cap_global),
    )
    verdict = RateVerdict(allowed=True, retry_after=0)
    for identifier, cap in dimensions:
        verdict = await limiter.check(
            bucket=bucket, identifier=identifier,
            max_attempts=cap, window_seconds=window,
        )
        if not verdict.allowed:
            break
    if not verdict.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "demo_ai_daily_limit",
                "message": (
                    "You've reached today's limit for the AI assistant on "
                    "the public demo. This is a shared, synthetic-data demo "
                    "— set up your own private OwnChart instance to ask "
                    "without limits."
                ),
            },
            headers={"Retry-After": str(verdict.retry_after)},
        )
