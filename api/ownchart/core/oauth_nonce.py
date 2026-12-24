"""Single-use consumption of OAuth state nonces.

The signed OAuth state (core.oauth_state) is tamper-evident and
expires after 10 minutes, but on its own it can be replayed inside
that window. EHR connectors get single use from their OAuthSession
row, deleted on the first callback. Flows with no such row (Google
Calendar) record the state's csrf_nonce here instead: the first
callback claims it with Redis `SET NX`, any later callback with the
same nonce is refused.

Fails closed: if Redis cannot be reached the claim fails and the
callback is refused.
"""

from __future__ import annotations

import hashlib
from typing import Any

from .config import get_settings
from .logger import get_logger
from .oauth_state import DEFAULT_OAUTH_STATE_TTL_SECONDS

log = get_logger("ownchart.core.oauth_nonce")

_KEY_PREFIX = "ownchart:oauth_nonce:"

# A little longer than the state's own lifetime so a nonce cannot
# expire from Redis while its state is still accepted.
NONCE_TTL_SECONDS = DEFAULT_OAUTH_STATE_TTL_SECONDS + 60

_client: Any = None


class NonceStoreUnavailable(RuntimeError):
    """Redis could not be reached; the caller must refuse the flow."""


def _redis() -> Any:
    global _client
    if _client is None:
        import redis.asyncio as aioredis

        _client = aioredis.from_url(  # type: ignore[no-untyped-call]
            get_settings().redis_url, encoding="utf-8", decode_responses=True,
        )
    return _client


async def claim_oauth_nonce(flow: str, nonce: str) -> bool:
    """Claim `nonce` for `flow`. True on the first claim, False on any
    replay. Raises NonceStoreUnavailable if Redis fails."""
    if not nonce:
        return False
    digest = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
    key = f"{_KEY_PREFIX}{flow}:{digest}"
    try:
        created = await _redis().set(key, "1", nx=True, ex=NONCE_TTL_SECONDS)
    except Exception as e:  # noqa: BLE001
        log.warning("oauth_nonce_store_unavailable", error_type=type(e).__name__)
        raise NonceStoreUnavailable("nonce store unavailable") from None
    return bool(created)
