"""Migrations run as an explicit deploy step, not at api start (ownchart#13).

Two halves:
  - the compose files: the api command never runs alembic; a one-shot
    `migrate` service does, and api/worker wait for it to succeed;
  - deploy.sh / deploy-demo.sh: build -> backup -> migrate -> `up -d`, and a
    failed migration stops the deploy before api/worker/web roll out.

The deploy scripts run against the shims defined in test_deploy_backup.py.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from ownchart.tests.test_deploy_backup import BASH, DOCKER_SHIM, Deploy, _write_exec, git

REPO_ROOT = Path(__file__).resolve().parents[3]
INFRA = REPO_ROOT / "infra"
COMPOSE_FILES = ["docker-compose.yml", "docker-compose.demo.yml"]


def _load(name: str) -> dict[str, Any]:
    with (INFRA / name).open() as f:
        data: dict[str, Any] = yaml.safe_load(f)
    return data


def _command_text(service: dict[str, Any]) -> str:
    cmd = service.get("command", "")
    return " ".join(cmd) if isinstance(cmd, list) else str(cmd)


# --- compose files ------------------------------------------------------------


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_api_and_worker_commands_never_migrate(name: str) -> None:
    services = _load(name)["services"]
    for svc in ("api", "worker"):
        assert "alembic" not in _command_text(services[svc]), f"{name}:{svc}"
    assert _command_text(services["api"]).startswith("uvicorn ownchart.main:app")


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_migrate_service_is_a_one_shot_alembic_upgrade(name: str) -> None:
    services = _load(name)["services"]
    mig = services["migrate"]
    assert mig["command"] == ["alembic", "upgrade", "head"]
    assert mig["restart"] == "no"
    assert "ports" not in mig
    assert mig["depends_on"] == {"postgres": {"condition": "service_healthy"}}
    # Same image recipe, environment and mounts as api, so a migration sees
    # exactly the settings the app will run with.
    assert mig["build"] == services["api"]["build"]
    assert mig["environment"] == services["api"]["environment"]
    assert mig["volumes"] == services["api"]["volumes"]


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_api_and_worker_wait_for_successful_migration(name: str) -> None:
    services = _load(name)["services"]
    for svc in ("api", "worker"):
        dep = services[svc]["depends_on"]["migrate"]
        assert dep == {"condition": "service_completed_successfully"}, f"{name}:{svc}"


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_api_worker_migrate_share_one_image_name(name: str) -> None:
    # Separate default image names would let `--no-build` build a fresh
    # migrate image from new source and migrate past the api image in use.
    services = _load(name)["services"]
    names = {services[s].get("image") for s in ("api", "worker", "migrate")}
    assert len(names) == 1 and None not in names


def test_demo_and_base_image_names_differ() -> None:
    # Both stacks can run on one host; a shared tag would let one build
    # replace the other's image.
    base = _load("docker-compose.yml")["services"]["api"]["image"]
    demo = _load("docker-compose.demo.yml")["services"]["api"]["image"]
    assert base != demo


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_postgres_healthcheck_uses_tcp(name: str) -> None:
    # On a fresh data dir the init server listens on the socket only; a
    # socket check passes early and migrate's TCP connect is refused.
    test = " ".join(_load(name)["services"]["postgres"]["healthcheck"]["test"])
    assert "pg_isready -h 127.0.0.1" in test


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_migrate_has_no_inherited_healthcheck(name: str) -> None:
    assert _load(name)["services"]["migrate"]["healthcheck"] == {"disable": True}


def test_images_override_points_migrate_at_the_api_image() -> None:
    services = _load("docker-compose.images.yml")["services"]
    assert services["migrate"]["image"] == services["api"]["image"]
    assert "ownchart-api" in services["migrate"]["image"]


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
@pytest.mark.parametrize(
    "files",
    [
        ["docker-compose.yml"],
        ["docker-compose.yml", "docker-compose.images.yml"],
        ["docker-compose.demo.yml"],
    ],
)
def test_compose_config_validates(files: list[str], tmp_path: Path) -> None:
    env = tmp_path / "env"
    env.write_text("POSTGRES_PASSWORD=x\nSESSION_SECRET=x\nOWNCHART_TOKEN_DEK=x\n")
    args = ["docker", "compose"]
    for f in files:
        args += ["-f", str(INFRA / f)]
    args += ["--env-file", str(env), "config", "--quiet"]
    r = subprocess.run(args, capture_output=True, text=True, timeout=60)  # noqa: S603
    assert r.returncode == 0, r.stderr


# --- deploy.sh ----------------------------------------------------------------


@pytest.fixture
def deploy(tmp_path: Path) -> Deploy:
    return Deploy(tmp_path)


def _first(events: list[str], prefix: str) -> int:
    return next(i for i, e in enumerate(events) if e.startswith(prefix))


def test_order_build_backup_migrate_up(deploy: Deploy) -> None:
    deploy.existing_db()
    r = deploy.run()
    assert r.returncode == 0, r.stderr
    ev = deploy.events()
    build = _first(ev, "COMPOSE_BUILD")
    dump = ev.index("PG_DUMP")
    check = ev.index("PG_RESTORE_CHECK")
    migrate = _first(ev, "MIGRATE")
    up = _first(ev, "COMPOSE_UP")
    assert build < dump < check < migrate < up
    assert sum(e.startswith("COMPOSE_UP") for e in ev) == 1
    for flag in ("--rm", "-T", "--no-deps", "migrate"):
        assert flag in ev[migrate].split()
    # postgres is brought up on its own right before the migration, after
    # the backup. It may be recreated there (ownchart#103): compose does that
    # only when its config or networks changed, e.g. the move onto the
    # internal data network.
    assert ev[migrate - 1].startswith("PG_ONLY_UP")
    assert check < migrate - 1
    pg_up = ev[migrate - 1].split()
    assert "--wait" in pg_up and pg_up[-1] == "postgres"
    assert "--no-recreate" not in pg_up
    assert "--force-recreate" not in pg_up
    # the rollout does not rebuild
    assert "--build" not in ev[up]


def test_no_build_skips_build_but_still_backs_up_and_migrates(deploy: Deploy) -> None:
    deploy.existing_db()
    r = deploy.run("--no-build")
    assert r.returncode == 0, r.stderr
    ev = deploy.events()
    assert not any(e.startswith("COMPOSE_BUILD") for e in ev)
    assert ev.index("PG_DUMP") < _first(ev, "MIGRATE") < _first(ev, "COMPOSE_UP")


def test_first_deploy_migrates_without_backup(deploy: Deploy) -> None:
    r = deploy.run()
    assert r.returncode == 0, r.stderr
    ev = deploy.events()
    assert "PG_DUMP" not in ev
    assert _first(ev, "COMPOSE_BUILD") < _first(ev, "MIGRATE") < _first(ev, "COMPOSE_UP")


def test_migration_failure_aborts_before_rollout(deploy: Deploy) -> None:
    deploy.existing_db()
    r = deploy.run(FAKE_MIGRATE_FAIL="1")
    assert r.returncode != 0
    assert "Migration failed" in r.stderr
    assert not deploy.compose_up_ran()
    # the backup taken before the failed migration is kept for restore
    assert len(deploy.dumps()) == 1


def test_postgres_not_ready_means_no_migration(deploy: Deploy) -> None:
    deploy.existing_db()
    r = deploy.run(FAKE_PG_WAIT_FAIL="1")
    assert r.returncode != 0
    assert "Migration failed" in r.stderr
    ev = deploy.events()
    assert not any(e.startswith("MIGRATE") for e in ev)
    assert not deploy.compose_up_ran()


def test_backup_failure_means_no_migration(deploy: Deploy) -> None:
    deploy.existing_db()
    r = deploy.run(FAKE_DUMP="fail")
    assert r.returncode != 0
    ev = deploy.events()
    assert not any(e.startswith("MIGRATE") for e in ev)
    assert not deploy.compose_up_ran()


def test_build_failure_stops_before_backup(deploy: Deploy) -> None:
    deploy.existing_db()
    r = deploy.run(FAKE_BUILD_FAIL="1")
    assert r.returncode != 0
    assert "Image build failed" in r.stderr
    ev = deploy.events()
    assert "PG_DUMP" not in ev
    assert not any(e.startswith("MIGRATE") for e in ev)
    assert not deploy.compose_up_ran()


# --- deploy-demo.sh -----------------------------------------------------------


class DemoDeploy(Deploy):
    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        shutil.copy2(INFRA / "deploy-demo.sh", self.repo / "infra" / "deploy-demo.sh")
        (self.repo / "infra" / ".env.demo").write_text("POSTGRES_PASSWORD=demo\n")
        self.commit("add deploy-demo.sh")
        # deploy-demo.sh ships local main by default (ownchart#94); the
        # fixture repo works on dev, so main starts at the same commit.
        git(self.repo, "branch", "main")
        _write_exec(self.bin / "docker", DOCKER_SHIM)
        # The demo script hands data dirs to uid 1000; the test user may not be it.
        _write_exec(self.bin / "chown", "#!/usr/bin/env bash\nexit 0\n")

    def run_demo(
        self, *args: str, unset: str = "", bash: str = "", **env: str
    ) -> subprocess.CompletedProcess[str]:
        """Run deploy-demo.sh.

        `unset` is a space-separated list of default env vars to drop; `bash`
        picks the shell. Both are str so callers can still pass **dict[str, str].
        """
        shell = bash or BASH
        assert shell is not None
        full_env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.repo),
            "OWNCHART_DEMO_USER": "deployer",
            "OWNCHART_DEMO_HOST": "demo.invalid",
            "OWNCHART_DEMO_DIR": str(self.remote),
            "SHIM_LOG_DIR": str(self.logs),
            "FAKE_REMOTE_DIR": str(self.remote),
            "FAKE_REPO": str(self.repo),
            **env,
        }
        for name in unset.split():
            full_env.pop(name, None)
        return subprocess.run(  # noqa: S603 - fixed script path, shimmed PATH
            [shell, str(self.repo / "infra" / "deploy-demo.sh"), *args],
            env=full_env,
            capture_output=True,
            text=True,
            timeout=60,
        )


def test_demo_deploy_migrates_before_up(tmp_path: Path) -> None:
    d = DemoDeploy(tmp_path)
    r = d.run_demo()
    assert r.returncode == 0, r.stderr
    ev = d.events()
    migrate = _first(ev, "MIGRATE")
    assert _first(ev, "COMPOSE_BUILD") < migrate < _first(ev, "COMPOSE_UP")
    assert "--build" not in ev[_first(ev, "COMPOSE_UP")]
    # Same as deploy.sh: postgres alone, allowed to recreate (ownchart#103).
    assert ev[migrate - 1].startswith("PG_ONLY_UP")
    pg_up = ev[migrate - 1].split()
    assert "--wait" in pg_up and pg_up[-1] == "postgres"
    assert "--no-recreate" not in pg_up
    assert "--force-recreate" not in pg_up


def test_demo_migration_failure_aborts_before_up(tmp_path: Path) -> None:
    d = DemoDeploy(tmp_path)
    r = d.run_demo(FAKE_MIGRATE_FAIL="1")
    assert r.returncode != 0
    assert not d.compose_up_ran()


def test_demo_build_failure_stops_before_migration(tmp_path: Path) -> None:
    d = DemoDeploy(tmp_path)
    r = d.run_demo(FAKE_BUILD_FAIL="1")
    assert r.returncode != 0
    ev = d.events()
    assert not any(e.startswith("MIGRATE") for e in ev)
    assert not d.compose_up_ran()
