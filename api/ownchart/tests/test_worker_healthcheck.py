"""Worker container healthcheck (ownchart#109).

Redis is replaced by a fake client patched over ``redis.asyncio.from_url``,
so these tests need no Redis and no network.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from typing import Any

import pytest
import redis.asyncio as aioredis

from ownchart.routes.health import WORKER_HEARTBEAT_KEY, WORKER_HEARTBEAT_TTL_SECONDS
from ownchart.workers import healthcheck as hc

SECRET_URL = "redis://:hunter2-redis-pass@redis-secret-host:6379/0"


class FakeRedis:
    def __init__(self, value: object = None, *, get_exc: BaseException | None = None,
                 hang: bool = False) -> None:
        self.value = value
        self.get_exc = get_exc
        self.hang = hang
        self.closed = False
        self.from_url_args: tuple[Any, ...] = ()
        self.from_url_kwargs: dict[str, Any] = {}
        self.keys: list[str] = []

    async def get(self, key: str) -> object:
        self.keys.append(key)
        if self.hang:
            await asyncio.sleep(60)
        if self.get_exc is not None:
            raise self.get_exc
        return self.value

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def secret_url(monkeypatch: pytest.MonkeyPatch) -> str:
    from ownchart.core import config

    class _S:
        redis_url = SECRET_URL

    monkeypatch.setattr(config, "get_settings", lambda: _S())
    return SECRET_URL


def _install(monkeypatch: pytest.MonkeyPatch, fake: FakeRedis) -> FakeRedis:
    def from_url(*args: Any, **kwargs: Any) -> FakeRedis:
        fake.from_url_args = args
        fake.from_url_kwargs = kwargs
        return fake

    monkeypatch.setattr(aioredis, "from_url", from_url)
    return fake


def _run(capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = hc.main()
    out, err = capsys.readouterr()
    return code, out, err


# --- evaluate_heartbeat (pure) ---------------------------------------------------

NOW = 1_800_000_000.0
TTL = WORKER_HEARTBEAT_TTL_SECONDS


@pytest.mark.parametrize("age", [0, 1, 60, TTL])
def test_fresh_heartbeat_passes(age: int) -> None:
    hc.evaluate_heartbeat(str(int(NOW) - age), NOW, TTL)


def test_bytes_heartbeat_passes() -> None:
    hc.evaluate_heartbeat(str(int(NOW)).encode(), NOW, TTL)


def test_small_clock_step_back_passes() -> None:
    hc.evaluate_heartbeat(str(int(NOW) + hc.MAX_FUTURE_SKEW_SECONDS), NOW, TTL)


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (None, "missing heartbeat"),
        ("", "malformed heartbeat"),
        ("   ", "malformed heartbeat"),
        ("abc", "malformed heartbeat"),
        ("1.5", "malformed heartbeat"),
        ("-5", "malformed heartbeat"),
        ("+1800000000", "malformed heartbeat"),
        ("1_800_000_000", "malformed heartbeat"),
        ("\u0661\u0662", "malformed heartbeat"),  # Arabic-Indic digits
        (b"\xff\xfe", "malformed heartbeat"),
        (12345, "malformed heartbeat"),
        (str(int(NOW) - TTL - 1), "stale heartbeat"),
        ("0", "stale heartbeat"),
        (str(int(NOW) + hc.MAX_FUTURE_SKEW_SECONDS + 1), "heartbeat in the future"),
        ("9" * 40, "heartbeat in the future"),
    ],
)
def test_bad_heartbeat_fails(raw: object, reason: str) -> None:
    with pytest.raises(hc.HeartbeatError) as exc:
        hc.evaluate_heartbeat(raw, NOW, TTL)
    assert exc.value.reason == reason


def test_limits_are_pinned() -> None:
    # The writer stores the key with the TTL the probe uses for age (both
    # from routes.health); the future-skew allowance stays small.
    assert TTL == 180
    assert hc.MAX_FUTURE_SKEW_SECONDS == 30


# --- main() end to end with a fake Redis -----------------------------------------


def test_main_healthy(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
                      secret_url: str) -> None:
    fake = _install(monkeypatch, FakeRedis(str(int(time.time()))))
    code, out, err = _run(capsys)
    assert (code, out, err) == (0, "", "")
    assert fake.keys == [WORKER_HEARTBEAT_KEY]
    assert fake.closed
    assert fake.from_url_args == (secret_url,)
    assert fake.from_url_kwargs["socket_connect_timeout"] == hc.SOCKET_TIMEOUT_SECONDS
    assert fake.from_url_kwargs["socket_timeout"] == hc.SOCKET_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    ("age_or_value", "reason"),
    [
        (None, "missing heartbeat"),
        ("", "malformed heartbeat"),
        ("not-a-number", "malformed heartbeat"),
        (TTL + 5, "stale heartbeat"),
    ],
)
def test_main_unhealthy_heartbeat(monkeypatch: pytest.MonkeyPatch,
                                  capsys: pytest.CaptureFixture[str], secret_url: str,
                                  age_or_value: object, reason: str) -> None:
    # An int parameter is an age in seconds, resolved against the real clock.
    value = (str(int(time.time()) - age_or_value) if isinstance(age_or_value, int)
             else age_or_value)
    fake = _install(monkeypatch, FakeRedis(value))
    code, out, err = _run(capsys)
    assert code == 1
    assert out == ""
    assert err == f"worker healthcheck failed: {reason}\n"
    assert fake.closed


def _assert_no_leak(text: str) -> None:
    for fragment in ("hunter2", "redis-secret-host", "redis://", SECRET_URL):
        assert fragment not in text


def test_main_redis_error_does_not_leak_url(monkeypatch: pytest.MonkeyPatch,
                                            capsys: pytest.CaptureFixture[str],
                                            secret_url: str) -> None:
    exc = ConnectionError(f"Error connecting to {secret_url}")
    fake = _install(monkeypatch, FakeRedis(get_exc=exc))
    code, out, err = _run(capsys)
    assert code == 1
    assert err == "worker healthcheck failed: redis unreachable\n"
    _assert_no_leak(out + err)
    assert fake.closed


def test_main_from_url_error_does_not_leak_url(monkeypatch: pytest.MonkeyPatch,
                                               capsys: pytest.CaptureFixture[str],
                                               secret_url: str) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise ValueError(f"bad url {secret_url}")

    monkeypatch.setattr(aioredis, "from_url", boom)
    code, out, err = _run(capsys)
    assert code == 1
    assert err == "worker healthcheck failed: redis unreachable\n"
    _assert_no_leak(out + err)


def test_main_timeout(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
                      secret_url: str) -> None:
    monkeypatch.setattr(hc, "OVERALL_TIMEOUT_SECONDS", 0.05)
    fake = _install(monkeypatch, FakeRedis(hang=True))
    start = time.monotonic()
    code, out, err = _run(capsys)
    assert time.monotonic() - start < 5
    assert code == 1
    assert err == "worker healthcheck failed: redis timeout\n"
    _assert_no_leak(out + err)
    assert fake.closed


def test_main_settings_error_does_not_leak(monkeypatch: pytest.MonkeyPatch,
                                           capsys: pytest.CaptureFixture[str]) -> None:
    from ownchart.core import config

    def broken() -> None:
        raise config.ConfigError(f"Refusing to start: {SECRET_URL}")

    monkeypatch.setattr(config, "get_settings", broken)
    code, out, err = _run(capsys)
    assert code == 1
    assert err == "worker healthcheck failed: settings unavailable\n"
    _assert_no_leak(out + err)


def test_main_unexpected_error(monkeypatch: pytest.MonkeyPatch,
                               capsys: pytest.CaptureFixture[str]) -> None:
    async def explode() -> None:
        raise RuntimeError(SECRET_URL)

    monkeypatch.setattr(hc, "check", explode)
    code, out, err = _run(capsys)
    assert code == 1
    assert err == "worker healthcheck failed: unexpected error\n"
    _assert_no_leak(out + err)


def test_module_imports_nothing_from_ownchart_at_load() -> None:
    # An import-time settings or engine error would print a traceback that
    # can quote database_url; the ownchart imports live inside check().
    import ast
    from pathlib import Path

    tree = ast.parse(Path(hc.__file__).read_text())
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and not (node.module or "").startswith("ownchart")
        if isinstance(node, ast.Import):
            assert not any(a.name.startswith("ownchart") for a in node.names)


def test_cli_exit_code_against_unreachable_redis() -> None:
    # Real `python -m` run: nothing listens on port 1, so the probe must exit
    # 1 with the fixed message and no URL. Settings come from the test env.
    env_url = "redis://:hunter2-redis-pass@127.0.0.1:1/0"
    proc = subprocess.run(
        [sys.executable, "-m", "ownchart.workers.healthcheck"],
        env={**os.environ, "OWNCHART_REDIS_URL": env_url},
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert proc.stderr == "worker healthcheck failed: redis unreachable\n"
    assert "hunter2" not in proc.stderr and "redis://" not in proc.stderr


# --- the writer: heartbeat task in the arq worker --------------------------------


class RecordingRedis:
    def __init__(self, *, fail_first: int = 0) -> None:
        self.sets: list[tuple[str, str, int]] = []
        self.deleted: list[str] = []
        self.fail_first = fail_first

    async def set(self, key: str, value: str, ex: int) -> None:
        if self.fail_first:
            self.fail_first -= 1
            raise ConnectionError("redis://:hunter2@redis:6379/0 down")
        self.sets.append((key, value, ex))

    async def delete(self, key: str) -> None:
        self.deleted.append(key)


def test_heartbeat_is_not_an_arq_cron() -> None:
    # arq starts crons only while job_counter < max_jobs, so a cron heartbeat
    # expires while two long extractions hold both slots (#109).
    from ownchart.workers import vision_extract_job as vej

    names = [getattr(c, "name", "") for c in vej.WorkerSettings.cron_jobs]
    assert not any("heartbeat" in n for n in names)
    assert vej.WorkerSettings.on_shutdown is vej._on_shutdown
    assert vej.WORKER_HEARTBEAT_INTERVAL_SECONDS * 2 < TTL


async def test_heartbeat_written_by_writer_passes_the_probe() -> None:
    from ownchart.workers import vision_extract_job as vej

    r = RecordingRedis()
    await vej.write_worker_heartbeat(r)
    (key, value, ex), = r.sets
    assert (key, ex) == (WORKER_HEARTBEAT_KEY, TTL)
    hc.evaluate_heartbeat(value, time.time(), TTL)


async def test_startup_starts_heartbeat_before_recovery_and_shutdown_stops_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ownchart.workers import vision_extract_job as vej

    r = RecordingRedis(fail_first=1)
    heartbeat_running_at_recovery: list[bool] = []

    async def _recovery(ctx: dict[str, Any]) -> None:
        heartbeat_running_at_recovery.append(vej._HEARTBEAT_TASK in ctx)

    async def _noop(ctx: dict[str, Any]) -> int:
        return 0

    monkeypatch.setattr(vej, "WORKER_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    from ownchart.core import config
    monkeypatch.setattr(config, "effective_config_report", lambda: {})
    monkeypatch.setattr(vej, "_reenqueue_stranded_jobs", _recovery)
    monkeypatch.setattr(vej, "reenqueue_stranded_pdf_renders", _noop)
    monkeypatch.setattr(vej, "reenqueue_stranded_exports", _noop)
    monkeypatch.setattr(vej, "retry_deletion_ledger_cron", _noop)

    ctx: dict[str, Any] = {"redis": r}
    await vej._on_startup(ctx)
    assert heartbeat_running_at_recovery == [True]
    task = ctx[vej._HEARTBEAT_TASK]
    # The first write failed; the loop must survive it and keep writing.
    for _ in range(200):
        if len(r.sets) >= 2:
            break
        await asyncio.sleep(0.01)
    assert len(r.sets) >= 2
    assert not task.done()

    await vej._on_shutdown(ctx)
    assert task.cancelled()
    assert r.deleted == [WORKER_HEARTBEAT_KEY]
    writes = len(r.sets)
    await asyncio.sleep(0.05)
    assert len(r.sets) == writes


async def test_shutdown_without_startup_is_safe() -> None:
    from ownchart.workers import vision_extract_job as vej

    await vej._on_shutdown({})
