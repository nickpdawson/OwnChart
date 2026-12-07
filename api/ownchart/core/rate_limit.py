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
            if not v.allowed and v.retry_after > worst.retry_after:
                worst = v
        return worst


# Module-level singleton — one limiter per api process, sharing the
# Redis pool and the in-process fallback dict across all endpoints.
_limiter = RateLimiter()


def get_rate_limiter() -> RateLimiter:
    return _limiter


# ---------------------------------------------------------------------------
# Trusted-proxy client-IP resolution (P1-8a)
#
# The old code took X-Forwarded-For's LEFTMOST value unconditionally, which
# is attacker-controlled: any client can send `X-Forwarded-For: 1.2.3.4` and
# evade a per-IP limit. The rule now is: only believe forwarded headers when
# the direct socket peer is a configured trusted proxy; otherwise use the
# peer verbatim and ignore the headers entirely.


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


def _ip_in_networks(ip_str: str, networks: list) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(addr in net for net in networks)


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def extract_client_ip(
    *,
    peer: str | None,
    xff: str | None,
    cf_connecting_ip: str | None,
    trusted_cidrs: list[str],
) -> str:
    """Resolve the real client IP under a trusted-proxy model. Pure.

    - No socket peer at all → ``"unknown"`` (a bounded shared bucket, never
      a bypass).
    - Peer is NOT a trusted proxy → return the peer; forwarded headers are
      attacker-controlled and are ignored.
    - Peer IS a trusted proxy →
        * honor ``CF-Connecting-IP`` if present + valid (Cloudflare's
          single-value real-client header), else
        * walk ``X-Forwarded-For`` right-to-left and return the first hop
          that is a valid IP and is NOT itself a trusted proxy, else
        * fall back to the peer.
    """
    if not peer:
        return "unknown"
    networks = _parse_networks(trusted_cidrs)
    if not _ip_in_networks(peer, networks):
        # Direct client (or an unconfigured proxy) — trust only the peer.
        return peer[:64]

    # Peer is trusted: forwarded headers are meaningful.
    if cf_connecting_ip:
        cf = cf_connecting_ip.strip()
        if _is_ip(cf):
            return cf[:64]

    if xff:
        hops = [h.strip() for h in xff.split(",") if h.strip()]
        for hop in reversed(hops):
            if _is_ip(hop) and not _ip_in_networks(hop, networks):
                return hop[:64]

    # Every forwarded hop was itself a trusted proxy (or absent/invalid) —
    # the most honest remaining signal is the peer.
    return peer[:64]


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
            trusted_cidrs=get_app_config().server.trusted_proxies,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("rate_limit_client_ip_error", error=f"{type(exc).__name__}: {exc}")
        return "unknown"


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
    identifiers = [f"ip:{client_ip(request)}"]
    if identifier:
        identifiers.append(f"id:{identifier.strip().lower()[:200]}")
    verdict = await get_rate_limiter().check_all(
        bucket=bucket,
        identifiers=identifiers,
        max_attempts=max_attempts,
        window_seconds=window_seconds,
    )
    if not verdict.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "rate_limited",
                "message": (
                    "Too many attempts. Wait a moment and try again."
                ),
            },
            headers={"Retry-After": str(verdict.retry_after)},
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
    v_sess = await limiter.check(
        bucket=bucket, identifier=session_ident,
        max_attempts=s.demo_ai_daily_cap_per_session,
        window_seconds=window,
    )
    v_ip = await limiter.check(
        bucket=bucket, identifier=f"ip:{client_ip(request)}",
        max_attempts=s.demo_ai_daily_cap_per_ip,
        window_seconds=window,
    )
    verdict = v_sess if not v_sess.allowed else v_ip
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
