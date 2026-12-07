"""Post-deploy smoke fails the deploy (ownchart#14).

deploy.sh and deploy-demo.sh run infra/post-deploy-smoke.sh on the host after
`compose up -d`. It must pass only when /readyz is 200 with the health.py
contract, `alembic current` equals the single `alembic heads` revision, and
web /login is 200, each retried so a slow start is not a failure.

Same shims as test_deploy_backup.py: no network, no docker, no real host.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ownchart.routes import health
from ownchart.tests.test_deploy_backup import (
    BASH,
    READYZ_DEGRADED,
    READYZ_OK,
    SECRETS,
    SMOKE_SH,
    Deploy,
    _write_exec,
)
from ownchart.tests.test_deploy_migrations import DemoDeploy

SLEEP_LOG_SHIM = """#!/usr/bin/env bash
echo "SLEEP $*" >> "$SHIM_LOG_DIR/events.log"
"""

FAST = {"OWNCHART_SMOKE_ATTEMPTS": "4", "OWNCHART_SMOKE_INTERVAL": "2"}


@pytest.fixture
def deploy(tmp_path: Path) -> Deploy:
    d = Deploy(tmp_path)
    d.existing_db()
    _write_exec(d.bin / "sleep", SLEEP_LOG_SHIM)
    return d


def _count(events: list[str], prefix: str) -> int:
    return sum(e.startswith(prefix) for e in events)


def _first(events: list[str], prefix: str) -> int:
    return next(i for i, e in enumerate(events) if e.startswith(prefix))


def _assert_failed_closed(r: subprocess.CompletedProcess[str], logs_cmd: str) -> None:
    assert r.returncode != 0
    assert "smoke failed" in r.stderr.lower()
    assert logs_cmd in r.stderr
    assert "post-deploy smoke passed" not in r.stdout
    assert "deploy complete" not in r.stdout.lower()


# --- happy path ----------------------------------------------------------------


def test_healthy_stack_passes_after_rollout(deploy: Deploy) -> None:
    r = deploy.run()
    assert r.returncode == 0, r.stderr
    ev = deploy.events()
    up = _first(ev, "COMPOSE_UP")
    readyz = _first(ev, "CURL_READYZ")
    heads = ev.index("ALEMBIC_heads")
    current = ev.index("ALEMBIC_current")
    login = _first(ev, "CURL_LOGIN")
    assert up < readyz < heads < current < login
    assert ev[readyz] == "CURL_READYZ http://127.0.0.1:8801/readyz"
    assert ev[login] == "CURL_LOGIN http://127.0.0.1:8800/login"
    assert "post-deploy smoke passed" in r.stdout
    assert "0057_epic_offline_access_scope" in r.stdout
    assert not any(e.startswith("SLEEP") for e in ev)


def test_no_build_path_also_runs_smoke(deploy: Deploy) -> None:
    r = deploy.run("--no-build", FAKE_LOGIN_CODES="500", **FAST)
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")


def test_curl_never_follows_redirects_and_uses_timeout(deploy: Deploy) -> None:
    r = deploy.run(OWNCHART_SMOKE_TIMEOUT="7")
    assert r.returncode == 0, r.stderr
    argv = deploy.log("curl_argv.log").splitlines()
    assert len(argv) == 2
    for line in argv:
        assert "--max-time 7" in line
        assert "-L" not in line.split() and "--location" not in line


def test_async_lanes_degraded_still_ready(deploy: Deploy) -> None:
    body = (
        '{"status":"ok","components":{"db":"ok","migrations":"ok",'
        '"storage":"ok","redis":"degraded","worker":"degraded"}}'
    )
    r = deploy.run(FAKE_READYZ_BODY=body)
    assert r.returncode == 0, r.stderr


def test_pretty_printed_readyz_body_is_accepted(deploy: Deploy) -> None:
    body = (
        '{\n  "status": "ok",\n  "components": {"db": "ok", "migrations": "ok", "storage": "ok"}\n}'
    )
    r = deploy.run(FAKE_READYZ_BODY=body)
    assert r.returncode == 0, r.stderr


# --- retries -------------------------------------------------------------------


def test_readyz_passes_on_retry_after_refused_then_503(deploy: Deploy) -> None:
    r = deploy.run(FAKE_READYZ_CODES="000,503,200", **FAST)
    assert r.returncode == 0, r.stderr
    ev = deploy.events()
    assert _count(ev, "CURL_READYZ") == 3
    assert [e for e in ev if e.startswith("SLEEP")] == ["SLEEP 2", "SLEEP 2"]
    assert "attempt 1/4: HTTP 000" in r.stderr
    assert "attempt 2/4: HTTP 503" in r.stderr
    assert "post-deploy smoke passed" in r.stdout


def test_login_passes_on_retry(deploy: Deploy) -> None:
    r = deploy.run(FAKE_LOGIN_CODES="502,000,200", **FAST)
    assert r.returncode == 0, r.stderr
    assert _count(deploy.events(), "CURL_LOGIN") == 3


def test_alembic_exec_passes_on_retry(deploy: Deploy, tmp_path: Path) -> None:
    # First `alembic current` fails (api container still starting), then works.
    flag = tmp_path / "current-failed-once"
    wrapper = deploy.bin / "docker"
    real = deploy.bin / "docker-real"
    wrapper.rename(real)
    _write_exec(
        wrapper,
        "#!/usr/bin/env bash\n"
        f'if [[ "$*" == *"alembic current"* && ! -e "{flag}" ]]; then\n'
        f'  touch "{flag}"; echo ALEMBIC_current_fail >> "$SHIM_LOG_DIR/events.log"; exit 1\n'
        "fi\n"
        f'exec "{real}" "$@"\n',
    )
    r = deploy.run(**FAST)
    assert r.returncode == 0, r.stderr
    ev = deploy.events()
    assert "ALEMBIC_current_fail" in ev
    assert _count(ev, "ALEMBIC_heads") == 2


def test_single_attempt_does_not_sleep(deploy: Deploy) -> None:
    r = deploy.run(
        FAKE_READYZ_CODES="503",
        OWNCHART_SMOKE_ATTEMPTS="1",
        OWNCHART_SMOKE_INTERVAL="5",
    )
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    ev = deploy.events()
    assert _count(ev, "CURL_READYZ") == 1
    assert not any(e.startswith("SLEEP") for e in ev)


def test_interval_zero_retries_without_sleep(deploy: Deploy) -> None:
    r = deploy.run(
        FAKE_READYZ_CODES="503,200",
        OWNCHART_SMOKE_ATTEMPTS="3",
        OWNCHART_SMOKE_INTERVAL="0",
    )
    assert r.returncode == 0, r.stderr
    assert not any(e.startswith("SLEEP") for e in deploy.events())


# --- /readyz fails closed --------------------------------------------------------


def test_persistent_503_fails_after_all_attempts(deploy: Deploy) -> None:
    r = deploy.run(FAKE_READYZ_CODES="503", **FAST)
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    ev = deploy.events()
    assert _count(ev, "CURL_READYZ") == 4
    assert _count(ev, "SLEEP") == 3
    # later checks never run once readiness has failed
    assert "ALEMBIC_heads" not in ev
    assert _count(ev, "CURL_LOGIN") == 0
    assert "failed after 4 attempts" in r.stderr
    # the degraded component is named, and the restore point is pointed at
    assert '"migrations":"degraded"' in r.stderr
    assert "data/backups/" in r.stderr
    # the rollout happened; the failure is reported, not hidden
    assert deploy.compose_up_ran()


def test_persistent_connection_refused_fails(deploy: Deploy) -> None:
    r = deploy.run(FAKE_READYZ_CODES="000", **FAST)
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    assert "HTTP 000" in r.stderr


def test_200_with_degraded_status_fails(deploy: Deploy) -> None:
    r = deploy.run(FAKE_READYZ_BODY=READYZ_DEGRADED, **FAST)
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    assert 'status is not "ok"' in r.stderr


@pytest.mark.parametrize("component", ["db", "migrations", "storage"])
def test_200_with_critical_component_degraded_fails(deploy: Deploy, component: str) -> None:
    body = READYZ_OK.replace(f'"{component}":"ok"', f'"{component}":"degraded"')
    assert body != READYZ_OK
    r = deploy.run(FAKE_READYZ_BODY=body, **FAST)
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    assert f"component {component} is not" in r.stderr


def test_200_missing_critical_component_fails(deploy: Deploy) -> None:
    body = '{"status":"ok","components":{"db":"ok","migrations":"ok"}}'
    r = deploy.run(FAKE_READYZ_BODY=body, **FAST)
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    assert "component storage is not" in r.stderr


@pytest.mark.parametrize(
    "body",
    [
        "",
        "<html>502 Bad Gateway</html>",
        '{"status":"ok"}',
        '{"detail":"Not Found"}',
        # the healthz shape, not readyz
        '{"status": "ok", "components": "ok"}',
    ],
)
def test_200_with_wrong_body_fails(deploy: Deploy, body: str) -> None:
    r = deploy.run(FAKE_READYZ_BODY=body, **FAST)
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    assert "body is not the /readyz JSON" in r.stderr


def test_non_readyz_error_body_is_not_echoed(deploy: Deploy) -> None:
    leak = "Traceback: postgresql://ownchart:" + SECRETS[0] + "@postgres/ownchart"
    r = deploy.run(FAKE_READYZ_CODES="500", FAKE_READYZ_ERR_BODY=leak, **FAST)
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    assert "Traceback" not in r.stdout + r.stderr
    assert SECRETS[0] not in r.stdout + r.stderr


# --- alembic fails closed -------------------------------------------------------


def test_alembic_current_behind_head_fails(deploy: Deploy) -> None:
    r = deploy.run(FAKE_ALEMBIC_CURRENT="0056_email_ci_unique", **FAST)
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    assert "0056_email_ci_unique" in r.stderr
    assert "0057_epic_offline_access_scope" in r.stderr
    assert _count(deploy.events(), "ALEMBIC_current") == 4
    assert _count(deploy.events(), "CURL_LOGIN") == 0


def test_multiple_alembic_heads_fail(deploy: Deploy) -> None:
    r = deploy.run(
        FAKE_ALEMBIC_HEADS="0057_a (head)\\n0057_b (head)",
        FAKE_ALEMBIC_CURRENT="0057_a (head)",
        **FAST,
    )
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    assert "exactly one alembic head, found 2" in r.stderr
    assert "ALEMBIC_current" not in deploy.events()


def test_no_alembic_head_fails(deploy: Deploy) -> None:
    r = deploy.run(FAKE_ALEMBIC_HEADS="", **FAST)
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    assert "found 0" in r.stderr


def test_unmigrated_database_fails(deploy: Deploy) -> None:
    # `alembic current` prints no revision when alembic_version is empty.
    r = deploy.run(FAKE_ALEMBIC_CURRENT="", **FAST)
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    assert "database is at ''" in r.stderr


def test_two_current_revisions_fail_even_if_one_is_head(deploy: Deploy) -> None:
    r = deploy.run(
        FAKE_ALEMBIC_CURRENT="0057_epic_offline_access_scope (head)\\n0040_other",
        **FAST,
    )
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")


@pytest.mark.parametrize("which", ["heads", "current"])
def test_alembic_command_failure_fails_and_hides_stderr(deploy: Deploy, which: str) -> None:
    r = deploy.run(FAKE_ALEMBIC_FAIL=which, **FAST)
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    assert f"'alembic {which}' failed" in r.stderr
    assert "connection refused" not in r.stderr
    assert "Context impl" not in r.stdout + r.stderr


def test_alembic_runs_in_the_api_container_without_tty(deploy: Deploy) -> None:
    r = deploy.run()
    assert r.returncode == 0, r.stderr
    docker = deploy.log("docker_argv.log").splitlines()
    alembic = [line for line in docker if "alembic" in line and " exec " in f" {line} "]
    assert alembic
    for line in alembic:
        assert "exec -T api alembic" in line
        assert "-f infra/docker-compose.yml --env-file infra/.env" in line


def test_alembic_commands_are_time_bounded(deploy: Deploy) -> None:
    _write_exec(
        deploy.bin / "timeout",
        '#!/usr/bin/env bash\necho "TIMEOUT $1" >> "$SHIM_LOG_DIR/events.log"\nshift\nexec "$@"\n',
    )
    r = deploy.run(OWNCHART_SMOKE_TIMEOUT="5")
    assert r.returncode == 0, r.stderr
    ev = deploy.events()
    # 30 + 6 * per-request timeout, once per alembic command
    assert [e for e in ev if e.startswith("TIMEOUT")] == ["TIMEOUT 60", "TIMEOUT 60"]


def test_alembic_timeout_expiry_fails_closed(deploy: Deploy) -> None:
    # `timeout` exits 124 when it kills the command.
    _write_exec(deploy.bin / "timeout", "#!/usr/bin/env bash\nexit 124\n")
    r = deploy.run(**FAST)
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    assert "'alembic heads' failed" in r.stderr


# --- web /login fails closed ------------------------------------------------------


@pytest.mark.parametrize("code", ["500", "404", "302", "000"])
def test_login_not_200_fails(deploy: Deploy, code: str) -> None:
    r = deploy.run(FAKE_LOGIN_CODES=code, **FAST)
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    assert f"HTTP {code}" in r.stderr
    assert _count(deploy.events(), "CURL_LOGIN") == 4
    assert "<html>" not in r.stdout + r.stderr


def test_login_200_with_stalled_body_fails(deploy: Deploy) -> None:
    r = deploy.run(FAKE_LOGIN_CODES="200stall", **FAST)
    _assert_failed_closed(r, "bash infra/deploy.sh --logs")
    assert "HTTP 000" in r.stderr


def test_login_stall_then_ok_passes(deploy: Deploy) -> None:
    r = deploy.run(FAKE_LOGIN_CODES="200stall,200", **FAST)
    assert r.returncode == 0, r.stderr


def test_missing_curl_on_host_fails_clearly(tmp_path: Path) -> None:
    # The helper checks for curl before anything else; an empty PATH hides it.
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    assert BASH is not None
    r = subprocess.run(  # noqa: S603 - fixed script path
        [
            BASH,
            str(SMOKE_SH),
            str(tmp_path),
            "infra/docker-compose.yml",
            "infra/.env",
            "-",
            "8801",
            "8800",
            "3",
            "1",
            "5",
        ],
        env={"PATH": str(empty)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 1
    assert "curl is not installed" in r.stderr


# --- the real /readyz output -----------------------------------------------------


def _smoke_readyz_regex() -> re.Pattern[str]:
    line = next(ln for ln in SMOKE_SH.read_text().splitlines() if ln.startswith("readyz_shape="))
    return re.compile(line.split("=", 1)[1].strip("'"))


@pytest.mark.parametrize(
    ("states", "ready"),
    [
        ((("ok", "ok"), "ok", ("ok", "ok")), True),
        ((("ok", "ok"), "ok", ("degraded", "degraded")), True),
        ((("ok", "degraded"), "ok", ("ok", "ok")), False),
        ((("degraded", "degraded"), "degraded", ("degraded", "degraded")), False),
    ],
)
def test_real_readyz_response_matches_smoke_contract(
    monkeypatch: pytest.MonkeyPatch,
    states: tuple[tuple[str, str], str, tuple[str, str]],
    ready: bool,
) -> None:
    # Serve the real route with its probes stubbed, so a change to the
    # response shape in health.py breaks this test before it breaks a deploy.
    db_mig, storage, redis_worker = states

    async def _db() -> tuple[str, str]:
        return db_mig

    async def _redis() -> tuple[str, str]:
        return redis_worker

    monkeypatch.setattr(health, "_check_db_and_migrations", _db)
    monkeypatch.setattr(health, "_check_storage", lambda: storage)
    monkeypatch.setattr(health, "_check_redis_and_worker", _redis)
    app = FastAPI()
    app.include_router(health.router)
    resp = TestClient(app).get("/readyz")

    compact = "".join(resp.text.split())
    assert _smoke_readyz_regex().fullmatch(compact), compact
    assert resp.status_code == (200 if ready else 503)
    assert compact.startswith('{"status":"ok",') is ready
    assert json.loads(resp.text)["status"] == ("ok" if ready else "degraded")


# --- knobs ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("knob", "value"),
    [
        ("OWNCHART_SMOKE_ATTEMPTS", "0"),
        ("OWNCHART_SMOKE_ATTEMPTS", "abc"),
        ("OWNCHART_SMOKE_ATTEMPTS", "1; touch pwned"),
        ("OWNCHART_SMOKE_TIMEOUT", "0"),
        ("OWNCHART_SMOKE_TIMEOUT", "-1"),
        ("OWNCHART_SMOKE_INTERVAL", "-1"),
        ("OWNCHART_SMOKE_INTERVAL", "1.5"),
        ("OWNCHART_SMOKE_INTERVAL", "$(id)"),
    ],
)
def test_bad_smoke_knob_rejected_before_anything_runs(
    deploy: Deploy, knob: str, value: str
) -> None:
    r = deploy.run(**{knob: value})
    assert r.returncode != 0
    assert knob in r.stderr
    assert deploy.log("ssh_argv.log") == ""
    assert deploy.events() == []


@pytest.mark.parametrize("flag", ["--logs", "--down"])
def test_bad_knob_does_not_block_logs_or_down(deploy: Deploy, flag: str) -> None:
    r = deploy.run(flag, OWNCHART_SMOKE_ATTEMPTS="0")
    assert r.returncode == 0, r.stderr
    assert deploy.events() == [f"COMPOSE_{flag.lstrip('-')}"]


def test_helper_rejects_wrong_arg_count(tmp_path: Path) -> None:
    assert BASH is not None
    r = subprocess.run(  # noqa: S603 - fixed script path
        [BASH, str(SMOKE_SH), str(tmp_path), "infra/docker-compose.yml"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 2
    assert "usage" in r.stderr


# --- secrets ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "env",
    [
        {"FAKE_READYZ_CODES": "503"},
        {"FAKE_ALEMBIC_CURRENT": "0056_email_ci_unique"},
        {"FAKE_LOGIN_CODES": "500"},
        {},
    ],
)
def test_no_secrets_in_output_or_argv(deploy: Deploy, env: dict[str, str]) -> None:
    r = deploy.run(**env, **FAST)
    argv = deploy.log("ssh_argv.log") + deploy.log("docker_argv.log") + deploy.log("curl_argv.log")
    for secret in SECRETS:
        assert secret not in r.stdout + r.stderr
        assert secret not in argv


# --- deploy-demo.sh ------------------------------------------------------------------


@pytest.fixture
def demo(tmp_path: Path) -> DemoDeploy:
    d = DemoDeploy(tmp_path)
    _write_exec(d.bin / "sleep", SLEEP_LOG_SHIM)
    return d


def test_demo_healthy_stack_passes_on_demo_ports(demo: DemoDeploy) -> None:
    r = demo.run_demo()
    assert r.returncode == 0, r.stderr
    ev = demo.events()
    assert _first(ev, "COMPOSE_UP") < _first(ev, "CURL_READYZ")
    assert "CURL_READYZ http://127.0.0.1:9981/readyz" in ev
    assert "CURL_LOGIN http://127.0.0.1:9988/login" in ev
    docker = demo.log("docker_argv.log").splitlines()
    alembic = [line for line in docker if "alembic" in line]
    assert alembic
    for line in alembic:
        assert "-f infra/docker-compose.demo.yml --env-file infra/.env.demo" in line
        assert "--project-name ownchart-demo exec -T api alembic" in line
    assert "post-deploy smoke passed" in r.stdout


def test_demo_readyz_passes_on_retry(demo: DemoDeploy) -> None:
    r = demo.run_demo(FAKE_READYZ_CODES="503,200", **FAST)
    assert r.returncode == 0, r.stderr
    assert _count(demo.events(), "CURL_READYZ") == 2


@pytest.mark.parametrize(
    "env",
    [
        {"FAKE_READYZ_CODES": "503"},
        {"FAKE_READYZ_BODY": READYZ_DEGRADED},
        {"FAKE_ALEMBIC_CURRENT": "0056_email_ci_unique"},
        {"FAKE_LOGIN_CODES": "500"},
    ],
)
def test_demo_fails_closed(demo: DemoDeploy, env: dict[str, str]) -> None:
    r = demo.run_demo(**env, **FAST)
    _assert_failed_closed(r, "bash infra/deploy-demo.sh --logs")
    assert "Demo deploy complete" not in r.stdout


def test_demo_bad_knob_rejected_before_ssh(demo: DemoDeploy) -> None:
    r = demo.run_demo(OWNCHART_SMOKE_ATTEMPTS="0")
    assert r.returncode != 0
    assert "OWNCHART_SMOKE_ATTEMPTS" in r.stderr
    assert demo.events() == []
