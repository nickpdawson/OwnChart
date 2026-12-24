"""Docker HEALTHCHECK for the arq worker container (ownchart#109).

The worker shares ``api/Dockerfile`` with the api, whose HEALTHCHECK curls
uvicorn on :8000. The worker serves no HTTP, so that probe failed forever and
Docker showed every healthy worker as ``(unhealthy)``. The compose files
override the probe with::

    python -m ownchart.workers.healthcheck

The worker is healthy when the heartbeat key exists and holds a recent Unix
timestamp. The worker writes it once a minute from a task on its event loop
(``vision_extract_job._worker_heartbeat_loop``), so a fresh key shows the
loop is running and can write to Redis, which is what ``/readyz`` reports as
``"worker": "ok"``. The task does not wait for a job slot, so a worker busy
with long extractions stays healthy.

The key is shared by every worker on the same Redis. Each stack runs one
worker, so a fresh key means this worker; with replicas, one live replica
would keep a stuck one green.

Exit 0 when healthy, 1 otherwise. On failure one fixed line goes to stderr.
Exception text is never printed: a Redis error message can carry the
connection URL, and ``redis_url`` can carry a password. For the same reason
the ownchart imports happen inside ``check()``: importing
``ownchart.routes.health`` resolves settings and builds the database engine,
and an uncaught error there would print a traceback that can quote
``database_url``.
"""

from __future__ import annotations

import asyncio
import sys
import time

# Per-socket limits plus an overall cap, all under the compose probe timeout
# so the process exits with our own status instead of being killed by Docker.
SOCKET_TIMEOUT_SECONDS = 3.0
OVERALL_TIMEOUT_SECONDS = 4.0

# The probe runs inside the worker container, so the writer and the reader
# share a clock; a future timestamp only appears when that clock steps
# backwards (an NTP correction). Allow a small step. Anything further ahead
# is not a heartbeat this worker wrote, so it fails.
MAX_FUTURE_SKEW_SECONDS = 30


class HeartbeatError(Exception):
    """A failed check. ``reason`` is a fixed string, safe to print."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def evaluate_heartbeat(raw: object, now: float, ttl_seconds: int) -> None:
    """Raise ``HeartbeatError`` unless ``raw`` is a fresh epoch timestamp."""
    if raw is None:
        raise HeartbeatError("missing heartbeat")
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("ascii")
        except UnicodeDecodeError:
            raise HeartbeatError("malformed heartbeat") from None
    if not isinstance(raw, str):
        raise HeartbeatError("malformed heartbeat")
    value = raw.strip()
    # int() accepts "+5", "1_000" and non-ASCII digits; the writer only ever
    # stores str(int(time.time())), so require plain ASCII digits.
    if not value or not value.isascii() or not value.isdigit():
        raise HeartbeatError("malformed heartbeat")
    age = now - int(value)
    if age < -MAX_FUTURE_SKEW_SECONDS:
        raise HeartbeatError("heartbeat in the future")
    if age > ttl_seconds:
        raise HeartbeatError("stale heartbeat")


async def _read_heartbeat(redis_url: str, key: str) -> object:
    import redis.asyncio as aioredis

    client = aioredis.from_url(  # type: ignore[no-untyped-call]
        redis_url,
        decode_responses=True,
        socket_connect_timeout=SOCKET_TIMEOUT_SECONDS,
        socket_timeout=SOCKET_TIMEOUT_SECONDS,
    )
    try:
        return await client.get(key)
    finally:
        await client.aclose()


async def check() -> None:
    """Raise ``HeartbeatError`` unless the worker heartbeat is fresh."""
    try:
        from ..core.config import get_settings
        from ..routes.health import (
            WORKER_HEARTBEAT_KEY,
            WORKER_HEARTBEAT_TTL_SECONDS,
        )

        redis_url = get_settings().redis_url
    except Exception:  # noqa: BLE001 - never print config error text
        raise HeartbeatError("settings unavailable") from None
    try:
        raw = await asyncio.wait_for(
            _read_heartbeat(redis_url, WORKER_HEARTBEAT_KEY), timeout=OVERALL_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        raise HeartbeatError("redis timeout") from None
    except Exception:  # noqa: BLE001 - message can embed the Redis URL
        raise HeartbeatError("redis unreachable") from None
    evaluate_heartbeat(raw, time.time(), WORKER_HEARTBEAT_TTL_SECONDS)


def main() -> int:
    try:
        asyncio.run(check())
    except HeartbeatError as exc:
        print(f"worker healthcheck failed: {exc.reason}", file=sys.stderr)
        return 1
    except BaseException:  # noqa: BLE001 - any other failure is unhealthy
        print("worker healthcheck failed: unexpected error", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
