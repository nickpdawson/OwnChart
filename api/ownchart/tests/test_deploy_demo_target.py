"""deploy-demo.sh targets only the demo host and ships main by default (ownchart#94).

The demo host comes from OWNCHART_DEMO_USER + OWNCHART_DEMO_HOST (+ optional
OWNCHART_DEMO_DIR). OWNCHART_DEPLOY_* belongs to deploy.sh and is never read,
so a half-set demo block fails closed instead of borrowing the personal host
or dir. With no --ref the script ships refs/heads/main, so running it while
dev is checked out cannot publish unreleased dev commits on the public demo.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from ownchart.tests.test_deploy_backup import git
from ownchart.tests.test_deploy_migrations import DemoDeploy

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DEMO_SSH = "deployer@demo.invalid"
PERSONAL_HOST = "personal.invalid"

SYSTEM_BASH = "/bin/bash" if Path("/bin/bash").exists() else None


class DemoTarget(DemoDeploy):
    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        # A personal deploy dir that must never be written by a demo deploy.
        self.personal = tmp_path / "personal-host"
        self.personal.mkdir()
        self.main_sha = git(self.repo, "rev-parse", "main")
        # Unreleased work on dev, ahead of main.
        (self.repo / "only-on-dev.txt").write_text("unreleased\n")
        self.dev_sha = self.commit("unreleased dev work")

    def personal_env(self) -> dict[str, str]:
        return {
            "OWNCHART_DEPLOY_USER": "personal",
            "OWNCHART_DEPLOY_HOST": PERSONAL_HOST,
            "OWNCHART_DEPLOY_DIR": str(self.personal),
        }

    def write_deploy_env(self, values: dict[str, str]) -> None:
        # infra/deploy.env is gitignored in the fixture, so the tree stays clean.
        body = "".join(f"{k}={v}\n" for k, v in values.items())
        (self.repo / "infra" / "deploy.env").write_text(body)

    def ssh_lines(self) -> list[str]:
        return self.log("ssh_argv.log").splitlines()

    def rsync_lines(self) -> list[str]:
        return self.log("rsync_argv.log").splitlines()

    def nothing_sent(self) -> bool:
        return not self.ssh_lines() and not self.rsync_lines() and self.events() == []

    def record(self) -> dict[str, object]:
        rec: dict[str, object] = json.loads((self.remote / "DEPLOYED.json").read_text())
        return rec


@pytest.fixture
def dt(tmp_path: Path) -> DemoTarget:
    return DemoTarget(tmp_path)


# --- host and dir isolation -----------------------------------------------------


def test_demo_vars_target_demo_host_and_dir_only(dt: DemoTarget) -> None:
    r = dt.run_demo(**dt.personal_env())
    assert r.returncode == 0, r.stderr
    ssh = dt.ssh_lines()
    assert ssh
    for line in ssh:
        assert DEMO_SSH in line
        assert PERSONAL_HOST not in line
        assert str(dt.personal) not in line
    rsync = dt.rsync_lines()
    assert rsync
    for line in rsync:
        assert line.endswith(f"{DEMO_SSH}:{dt.remote}/") or line.endswith(
            f"{DEMO_SSH}:{dt.remote}/infra/.env.demo"
        ), line
        assert PERSONAL_HOST not in line
    assert list(dt.personal.iterdir()) == []
    assert (dt.remote / "DEPLOYED.json").exists()


@pytest.mark.parametrize("missing", ["OWNCHART_DEMO_USER", "OWNCHART_DEMO_HOST"])
@pytest.mark.parametrize("how", ["unset", "empty"])
def test_missing_demo_var_fails_closed_even_with_deploy_vars(
    dt: DemoTarget, missing: str, how: str
) -> None:
    if how == "unset":
        r = dt.run_demo(unset=missing, **dt.personal_env())
    else:
        r = dt.run_demo(**{**dt.personal_env(), missing: ""})
    assert r.returncode == 1
    assert "OWNCHART_DEMO_USER and OWNCHART_DEMO_HOST" in r.stderr
    assert dt.nothing_sent()
    assert list(dt.personal.iterdir()) == []


@pytest.mark.parametrize("missing", ["OWNCHART_DEMO_USER", "OWNCHART_DEMO_HOST"])
def test_deploy_env_file_with_only_deploy_vars_fails_closed(dt: DemoTarget, missing: str) -> None:
    # The usual way to end up here: a deploy.env written for deploy.sh.
    dt.write_deploy_env(dt.personal_env())
    r = dt.run_demo(unset=missing)
    assert r.returncode == 1
    assert "OWNCHART_DEMO_USER and OWNCHART_DEMO_HOST" in r.stderr
    assert dt.nothing_sent()


def test_deploy_env_file_demo_block_is_used(dt: DemoTarget) -> None:
    dt.write_deploy_env(
        {
            **dt.personal_env(),
            "OWNCHART_DEMO_USER": "deployer",
            "OWNCHART_DEMO_HOST": "demo.invalid",
            "OWNCHART_DEMO_DIR": str(dt.remote),
        }
    )
    r = dt.run_demo(unset="OWNCHART_DEMO_USER OWNCHART_DEMO_HOST OWNCHART_DEMO_DIR")
    assert r.returncode == 0, r.stderr
    assert all(DEMO_SSH in line for line in dt.ssh_lines())
    assert list(dt.personal.iterdir()) == []


@pytest.mark.parametrize("flag", ["--logs", "--down"])
def test_logs_and_down_never_fall_back_to_deploy_host(dt: DemoTarget, flag: str) -> None:
    r = dt.run_demo(flag, unset="OWNCHART_DEMO_HOST", **dt.personal_env())
    assert r.returncode == 1
    assert dt.nothing_sent()


def test_demo_dir_does_not_inherit_deploy_dir(dt: DemoTarget) -> None:
    # --dry-run: the default dir is /opt/ownchart-demo, which the ssh shim
    # would otherwise try to create on this machine.
    r = dt.run_demo("--dry-run", unset="OWNCHART_DEMO_DIR", **dt.personal_env())
    assert r.returncode == 0, r.stderr
    rsync = dt.rsync_lines()
    assert len(rsync) == 1
    assert rsync[0].endswith(f"{DEMO_SSH}:/opt/ownchart-demo/")
    assert " -n " in f" {rsync[0]} "
    everything = "\n".join([*dt.ssh_lines(), *rsync, r.stdout, r.stderr])
    assert str(dt.personal) not in everything
    assert PERSONAL_HOST not in everything
    assert "demo.invalid:/opt/ownchart-demo" in r.stdout
    assert list(dt.personal.iterdir()) == []


def test_explicit_demo_dir_wins(dt: DemoTarget, tmp_path: Path) -> None:
    other = tmp_path / "demo-elsewhere"
    r = dt.run_demo("--dry-run", OWNCHART_DEMO_DIR=str(other), **dt.personal_env())
    assert r.returncode == 0, r.stderr
    assert dt.rsync_lines()[0].endswith(f"{DEMO_SSH}:{other}/")


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("OWNCHART_DEMO_USER", "-oProxyCommand=touch_pwned"),
        ("OWNCHART_DEMO_USER", "a@b"),
        ("OWNCHART_DEMO_USER", "a b"),
        ("OWNCHART_DEMO_HOST", "-oProxyCommand=touch_pwned"),
        ("OWNCHART_DEMO_HOST", "demo.invalid otherhost"),
        ("OWNCHART_DEMO_HOST", "demo.invalid:/tmp"),
        ("OWNCHART_DEMO_HOST", "user@demo.invalid"),
    ],
)
def test_unsafe_user_or_host_rejected_before_ssh(dt: DemoTarget, var: str, value: str) -> None:
    r = dt.run_demo(**{var: value})
    assert r.returncode == 1
    assert var in r.stderr
    assert dt.nothing_sent()


@pytest.mark.parametrize("value", ["relative/dir", "/with space/dir"])
def test_bad_demo_dir_rejected_before_ssh(dt: DemoTarget, value: str) -> None:
    r = dt.run_demo(OWNCHART_DEMO_DIR=value)
    assert r.returncode == 1
    assert "OWNCHART_DEMO_DIR" in r.stderr
    assert dt.nothing_sent()


# --- default ref is main --------------------------------------------------------


def test_default_ships_main_not_checked_out_dev(dt: DemoTarget) -> None:
    assert git(dt.repo, "rev-parse", "--abbrev-ref", "HEAD") == "dev"
    assert dt.main_sha != dt.dev_sha
    r = dt.run_demo()
    assert r.returncode == 0, r.stderr
    assert f"deploying main at {dt.main_sha}" in r.stdout
    assert dt.dev_sha not in r.stdout
    assert "./only-on-dev.txt" not in dt.log("rsync_tree.txt").splitlines()
    assert not (dt.remote / "only-on-dev.txt").exists()
    rec = dt.record()
    assert rec["ref"] == "main"
    assert rec["sha"] == dt.main_sha
    assert isinstance(rec["sha"], str) and SHA_RE.match(rec["sha"])
    history = (dt.remote / "DEPLOY_HISTORY.jsonl").read_text().splitlines()
    assert [json.loads(line)["sha"] for line in history] == [dt.main_sha]
    assert f"Demo deploy complete at {dt.main_sha} (main)" in r.stdout


def test_default_ships_main_from_detached_head(dt: DemoTarget) -> None:
    git(dt.repo, "checkout", "-q", "--detach", dt.dev_sha)
    r = dt.run_demo()
    assert r.returncode == 0, r.stderr
    assert dt.record()["sha"] == dt.main_sha


def test_default_follows_main_when_it_moves(dt: DemoTarget) -> None:
    git(dt.repo, "branch", "-f", "main", dt.dev_sha)
    r = dt.run_demo()
    assert r.returncode == 0, r.stderr
    assert dt.record() | {"deployed_at": "", "operator": ""} == {
        "sha": dt.dev_sha,
        "ref": "main",
        "deployed_at": "",
        "operator": "",
        "script": "deploy-demo.sh",
        "images_built": True,
    }
    assert (dt.remote / "only-on-dev.txt").exists()


def test_default_uses_main_branch_not_a_tag_called_main(dt: DemoTarget) -> None:
    git(dt.repo, "tag", "main", dt.dev_sha)
    r = dt.run_demo()
    assert r.returncode == 0, r.stderr
    assert dt.record()["sha"] == dt.main_sha
    assert not (dt.remote / "only-on-dev.txt").exists()


@pytest.mark.parametrize("form", ["sha", "branch", "equals"])
def test_explicit_ref_overrides_main(dt: DemoTarget, form: str) -> None:
    args = {
        "sha": ["--ref", dt.dev_sha],
        "branch": ["--ref", "dev"],
        "equals": ["--ref=dev"],
    }[form]
    r = dt.run_demo(*args)
    assert r.returncode == 0, r.stderr
    rec = dt.record()
    assert rec["sha"] == dt.dev_sha
    assert rec["ref"] == (dt.dev_sha if form == "sha" else "dev")
    assert (dt.remote / "only-on-dev.txt").exists()


@pytest.mark.parametrize("tag", [False, True])
def test_explicit_ref_main_matches_default(dt: DemoTarget, tag: bool) -> None:
    if tag:
        git(dt.repo, "tag", "main", dt.dev_sha)
    r = dt.run_demo("--ref", "main")
    assert r.returncode == 0, r.stderr
    assert dt.record()["sha"] == dt.main_sha
    assert dt.record()["ref"] == "main"


def test_missing_main_fails_closed_with_clear_message(dt: DemoTarget) -> None:
    git(dt.repo, "branch", "-D", "main")
    r = dt.run_demo()
    assert r.returncode == 1
    assert "No local main branch" in r.stderr
    assert "--ref" in r.stderr
    assert dt.nothing_sent()
    assert not (dt.remote / "DEPLOYED.json").exists()


def test_missing_main_branch_not_satisfied_by_a_tag(dt: DemoTarget) -> None:
    git(dt.repo, "branch", "-D", "main")
    git(dt.repo, "tag", "main", dt.dev_sha)
    r = dt.run_demo()
    assert r.returncode == 1
    assert "No local main branch" in r.stderr
    assert dt.nothing_sent()


def test_missing_main_dry_run_also_fails_closed(dt: DemoTarget) -> None:
    git(dt.repo, "branch", "-D", "main")
    r = dt.run_demo("--dry-run")
    assert r.returncode == 1
    assert "No local main branch" in r.stderr
    assert dt.nothing_sent()


def test_missing_main_with_explicit_ref_still_deploys(dt: DemoTarget) -> None:
    git(dt.repo, "branch", "-D", "main")
    r = dt.run_demo("--ref", "HEAD")
    assert r.returncode == 0, r.stderr
    assert dt.record()["sha"] == dt.dev_sha
    assert dt.record()["ref"] == "HEAD"


@pytest.mark.parametrize("flag", ["--logs", "--down"])
def test_logs_and_down_do_not_need_main(dt: DemoTarget, flag: str) -> None:
    git(dt.repo, "branch", "-D", "main")
    r = dt.run_demo(flag)
    assert r.returncode == 0, r.stderr
    assert dt.events() == [f"COMPOSE_{flag.lstrip('-')}"]


def test_dirty_dev_tree_refuses_even_though_main_is_clean(dt: DemoTarget) -> None:
    (dt.repo / "only-on-dev.txt").write_text("edited\n")
    r = dt.run_demo()
    assert r.returncode == 1
    assert "not clean" in r.stderr
    assert dt.nothing_sent()


@pytest.mark.skipif(SYSTEM_BASH is None, reason="no /bin/bash")
def test_demo_target_and_main_default_under_system_bash(dt: DemoTarget) -> None:
    # /bin/bash is 3.2 on macOS even when a newer bash is first on PATH.
    assert SYSTEM_BASH is not None
    bad = dt.run_demo(unset="OWNCHART_DEMO_HOST", bash=SYSTEM_BASH, **dt.personal_env())
    assert bad.returncode == 1
    assert dt.nothing_sent()
    r = dt.run_demo(bash=SYSTEM_BASH, **dt.personal_env())
    assert r.returncode == 0, r.stderr
    assert dt.record()["sha"] == dt.main_sha
    assert dt.record()["ref"] == "main"
    assert all(DEMO_SSH in line for line in dt.ssh_lines())
    git(dt.repo, "branch", "-D", "main")
    missing = dt.run_demo(bash=SYSTEM_BASH)
    assert missing.returncode == 1
    assert "No local main branch" in missing.stderr
