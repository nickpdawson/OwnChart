"""Deploys ship a committed git ref, never the working tree (ownchart#15).

deploy.sh and deploy-demo.sh refuse a dirty tree, resolve --ref (default
HEAD for deploy.sh, main for deploy-demo.sh) to a commit, `git archive` it
into a temp staging dir, rsync from there, and write DEPLOYED.json
(+ DEPLOY_HISTORY.jsonl) on the host after the rollout. These tests run the
real scripts against the shims in test_deploy_backup.py, in a throwaway git
repo.
"""

from __future__ import annotations

import json
import re
import shutil
import stat
from pathlib import Path
from typing import Any

import pytest

from ownchart.tests.test_deploy_backup import (
    ANTHROPIC_KEY,
    DB_PASSWORD,
    SECRETS,
    Deploy,
    git,
)
from ownchart.tests.test_deploy_migrations import DemoDeploy

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REAL_RSYNC = shutil.which("rsync")


class RefDeploy(Deploy):
    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.tmpdir = tmp_path / "tmpdir"
        self.tmpdir.mkdir()
        # Ignored local files a real checkout carries. None may reach the host.
        (self.repo / "Working Docs").mkdir()
        (self.repo / "Working Docs" / "phi-notes.md").write_text("real patient notes\n")
        (self.repo / "private").mkdir()
        (self.repo / "private" / "token.txt").write_text("private\n")
        (self.repo / "infra" / "deploy.env").write_text("# local deploy settings\n")
        (self.repo / "infra" / ".env.demo").write_text("POSTGRES_PASSWORD=localdemo\n")
        (self.repo / "infra" / "config.yaml").write_text("instance:\n  name: local\n")
        (self.repo / "marker.txt").write_text("head\n")
        self.head = self.commit("marker at head")

    def deploy(self, *args: str, **env: str):  # type: ignore[no-untyped-def]
        return self.run(*args, TMPDIR=str(self.tmpdir), **env)

    def shipped(self, dry: bool = False) -> list[str]:
        return self.log("rsync_tree_dry.txt" if dry else "rsync_tree.txt").splitlines()

    def record(self) -> dict[str, Any]:
        rec: dict[str, Any] = json.loads((self.remote / "DEPLOYED.json").read_text())
        return rec

    def staging_leftovers(self) -> list[Path]:
        return list(self.tmpdir.glob("ownchart-deploy.*"))

    def touched_host(self) -> bool:
        return bool(
            self.log("ssh_argv.log") or self.log("rsync_argv.log") or self.events() or self.dumps()
        )


@pytest.fixture
def rd(tmp_path: Path) -> RefDeploy:
    d = RefDeploy(tmp_path)
    d.existing_db()
    return d


# --- clean HEAD ---------------------------------------------------------------------


def test_clean_head_ships_staged_tree_and_records_sha(rd: RefDeploy) -> None:
    r = rd.deploy()
    assert r.returncode == 0, r.stderr

    sources = rd.log("rsync_sources.log").splitlines()
    assert len(sources) == 1
    assert sources[0].startswith(str(rd.tmpdir / "ownchart-deploy."))
    assert not sources[0].startswith(str(rd.repo))

    shipped = rd.shipped()
    for tracked in ("./.gitignore", "./marker.txt", "./infra/deploy.sh"):
        assert tracked in shipped
    for local_only in (
        "./anthropic_dev_key.txt",
        "./Working Docs/phi-notes.md",
        "./private/token.txt",
        "./infra/deploy.env",
        "./infra/.env.demo",
        "./infra/config.yaml",
    ):
        assert local_only not in shipped
    assert not any(p.startswith("./.git/") for p in shipped)
    assert not (rd.remote / "anthropic_dev_key.txt").exists()
    assert not (rd.remote / "Working Docs").exists()

    rec = rd.record()
    assert rec["sha"] == rd.head
    assert SHA_RE.match(rec["sha"])
    assert rec["ref"] == "HEAD"
    assert rec["script"] == "deploy.sh"
    assert rec["images_built"] is True
    assert re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$", rec["deployed_at"])
    assert "@" in rec["operator"]
    history = (rd.remote / "DEPLOY_HISTORY.jsonl").read_text().splitlines()
    assert [json.loads(line) for line in history] == [rec]
    assert rd.head in r.stdout
    assert rd.staging_leftovers() == []


def test_record_is_written_after_rollout(rd: RefDeploy) -> None:
    # Write DEPLOYED.json only once the new containers are up.
    marker = rd.logs / "events.log"
    rd.bin.joinpath("ssh").write_text(
        rd.bin.joinpath("ssh")
        .read_text()
        .replace(
            'exec bash -c "$*"',
            f'[[ "$*" == *DEPLOYED.json* ]] && echo RECORD >> "{marker}"\nexec bash -c "$*"',
        )
    )
    r = rd.deploy()
    assert r.returncode == 0, r.stderr
    ev = rd.events()
    up = next(i for i, e in enumerate(ev) if e.startswith("COMPOSE_UP"))
    assert (
        up < ev.index("RECORD") < next(i for i, e in enumerate(ev) if e.startswith("CURL_READYZ"))
    )


def test_second_deploy_appends_history(rd: RefDeploy) -> None:
    assert rd.deploy().returncode == 0
    # Two deploys inside one second would collide on the dump's file name.
    for dump in rd.dumps():
        dump.unlink()
    (rd.repo / "marker.txt").write_text("next\n")
    second = rd.commit("next")
    r = rd.deploy()
    assert r.returncode == 0, r.stderr
    history = [
        json.loads(line) for line in (rd.remote / "DEPLOY_HISTORY.jsonl").read_text().splitlines()
    ]
    assert [h["sha"] for h in history] == [rd.head, second]
    assert rd.record()["sha"] == second


# --- dirty trees ---------------------------------------------------------------------


def test_dirty_tracked_file_refuses_before_host(rd: RefDeploy) -> None:
    (rd.repo / "marker.txt").write_text("uncommitted edit\n")
    r = rd.deploy()
    assert r.returncode != 0
    assert "not clean" in r.stderr
    assert "marker.txt" in r.stderr
    assert not rd.touched_host()
    assert not (rd.remote / "DEPLOYED.json").exists()
    assert rd.staging_leftovers() == []


def test_staged_but_uncommitted_change_refuses(rd: RefDeploy) -> None:
    (rd.repo / "marker.txt").write_text("staged edit\n")
    git(rd.repo, "add", "marker.txt")
    r = rd.deploy()
    assert r.returncode != 0
    assert not rd.touched_host()


def test_untracked_file_refuses_before_host(rd: RefDeploy) -> None:
    (rd.repo / "stray-notes.md").write_text("not committed\n")
    r = rd.deploy()
    assert r.returncode != 0
    assert "stray-notes.md" in r.stderr
    assert not rd.touched_host()
    assert rd.staging_leftovers() == []


def test_ignored_files_do_not_count_as_dirty(rd: RefDeploy) -> None:
    (rd.repo / "Working Docs" / "more.md").write_text("ignored\n")
    r = rd.deploy()
    assert r.returncode == 0, r.stderr


def test_dirty_tree_refuses_with_ref_too(rd: RefDeploy) -> None:
    (rd.repo / "marker.txt").write_text("uncommitted edit\n")
    r = rd.deploy("--ref", rd.head)
    assert r.returncode != 0
    assert not rd.touched_host()


def test_dirty_tree_refuses_dry_run(rd: RefDeploy) -> None:
    (rd.repo / "stray.md").write_text("x\n")
    r = rd.deploy("--dry-run")
    assert r.returncode != 0
    assert not rd.touched_host()


def test_checkout_nested_in_another_repo_refuses(tmp_path: Path) -> None:
    # A copy of the scripts inside some other repo must not ship that repo.
    d = RefDeploy(tmp_path)
    outer = tmp_path / "outer"
    outer.mkdir()
    git(outer, "init", "-q", "-b", "main")
    shutil.copytree(d.repo, outer / "repo", ignore=shutil.ignore_patterns(".git"))
    git(outer, "add", "-A")
    git(outer, "commit", "-q", "-m", "outer")
    d.repo = outer / "repo"
    r = d.deploy()
    assert r.returncode != 0
    assert "not a git checkout" in r.stderr
    assert not d.touched_host()


def test_local_info_attributes_refuses(rd: RefDeploy) -> None:
    info = rd.repo / ".git" / "info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text("marker.txt export-ignore\n")
    r = rd.deploy()
    assert r.returncode != 0
    assert "info/attributes" in r.stderr
    assert not rd.touched_host()
    assert rd.staging_leftovers() == []


def test_not_a_git_checkout_refuses(rd: RefDeploy) -> None:
    shutil.rmtree(rd.repo / ".git")
    r = rd.deploy()
    assert r.returncode != 0
    assert "not a git checkout" in r.stderr
    assert not rd.touched_host()


@pytest.mark.parametrize("flag", ["--logs", "--down"])
def test_logs_and_down_work_on_dirty_tree(rd: RefDeploy, flag: str) -> None:
    (rd.repo / "marker.txt").write_text("uncommitted edit\n")
    (rd.repo / "stray.md").write_text("untracked\n")
    r = rd.deploy(flag)
    assert r.returncode == 0, r.stderr
    assert rd.events() == [f"COMPOSE_{flag.lstrip('-')}"]
    assert rd.log("rsync_argv.log") == ""
    assert not (rd.remote / "DEPLOYED.json").exists()
    assert rd.staging_leftovers() == []


# --- --ref ---------------------------------------------------------------------------


@pytest.fixture
def two_commits(rd: RefDeploy) -> tuple[RefDeploy, str, str]:
    old = rd.head
    git(rd.repo, "tag", "-a", "v-old", "-m", "old release")
    (rd.repo / "marker.txt").write_text("newer\n")
    (rd.repo / "only-in-new.txt").write_text("new\n")
    new = rd.commit("newer head")
    return rd, old, new


@pytest.mark.parametrize("form", ["tag", "sha", "short-sha", "equals", "head-tilde"])
def test_ref_deploys_that_commits_tree(two_commits: tuple[RefDeploy, str, str], form: str) -> None:
    rd, old, new = two_commits
    args = {
        "tag": ["--ref", "v-old"],
        "sha": ["--ref", old],
        "short-sha": ["--ref", old[:10]],
        "equals": [f"--ref={old}"],
        "head-tilde": ["--ref", "HEAD~1"],
    }[form]
    r = rd.deploy(*args)
    assert r.returncode == 0, r.stderr
    assert (rd.remote / "marker.txt").read_text() == "head\n"
    assert not (rd.remote / "only-in-new.txt").exists()
    assert "./only-in-new.txt" not in rd.shipped()
    rec = rd.record()
    assert rec["sha"] == old != new
    assert rec["ref"] == args[-1].removeprefix("--ref=")
    assert rd.staging_leftovers() == []


def test_ref_with_no_build_still_records(two_commits: tuple[RefDeploy, str, str]) -> None:
    rd, old, _ = two_commits
    r = rd.deploy("--no-build", "--ref", "v-old")
    assert r.returncode == 0, r.stderr
    assert not any(e.startswith("COMPOSE_BUILD") for e in rd.events())
    rec = rd.record()
    assert rec["sha"] == old
    # The containers may still run images from an earlier SHA.
    assert rec["images_built"] is False


@pytest.mark.parametrize(
    "ref",
    ["does-not-exist", "0" * 40, "v-old^{tree}"],
)
def test_unresolvable_ref_fails_closed(two_commits: tuple[RefDeploy, str, str], ref: str) -> None:
    rd, _, _ = two_commits
    r = rd.deploy("--ref", ref)
    assert r.returncode != 0
    assert "does not resolve to a commit" in r.stderr or "not a valid git ref" in r.stderr
    assert not rd.touched_host()
    assert rd.staging_leftovers() == []


@pytest.mark.parametrize(
    "ref",
    [
        "",
        "-n",
        "--output=/tmp/pwned",
        "HEAD;touch pwned",
        "$(touch pwned)",
        "HEAD pwned",
        'a"b',
        "a\\b",
        "a\nb",
    ],
)
def test_malformed_ref_rejected_before_git_or_host(rd: RefDeploy, ref: str) -> None:
    r = rd.deploy("--ref", ref)
    assert r.returncode == 2
    assert "not a valid git ref" in r.stderr
    assert not rd.touched_host()
    assert not (rd.repo / "pwned").exists()


@pytest.mark.parametrize(
    "args",
    [["--ref"], ["--bogus"], ["--logs", "--ref", "HEAD"], ["--down", "--no-build"]],
)
def test_bad_arguments_exit_before_host(rd: RefDeploy, args: list[str]) -> None:
    r = rd.deploy(*args)
    assert r.returncode == 2
    assert not rd.touched_host()


# --- staging dir cleanup ---------------------------------------------------------------


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"FAKE_BUILD_FAIL": "1"},
        {"FAKE_DUMP": "fail"},
        {"FAKE_MIGRATE_FAIL": "1"},
        {"FAKE_READYZ_CODES": "503", "OWNCHART_SMOKE_ATTEMPTS": "1"},
    ],
)
def test_staging_dir_removed_on_success_and_failure(rd: RefDeploy, env: dict[str, str]) -> None:
    r = rd.deploy(**env)
    assert (r.returncode == 0) is (env == {}), r.stderr
    assert rd.log("rsync_sources.log")  # a staging dir was created and used
    assert rd.staging_leftovers() == []


def test_staging_dir_removed_when_ssh_preflight_fails(rd: RefDeploy) -> None:
    rd.bin.joinpath("ssh").write_text("#!/usr/bin/env bash\nexit 255\n")
    r = rd.deploy()
    assert r.returncode != 0
    assert "Cannot SSH" in r.stderr
    assert rd.staging_leftovers() == []


# --- dry run -------------------------------------------------------------------------


def test_dry_run_changes_nothing_on_host(rd: RefDeploy) -> None:
    r = rd.deploy("--dry-run")
    assert r.returncode == 0, r.stderr
    argv = rd.log("rsync_argv.log")
    assert " -n " in f" {argv} " and "--delete" in argv
    assert "./marker.txt" in rd.shipped(dry=True)
    assert rd.log("rsync_tree.txt") == ""
    assert rd.events() == []
    assert not (rd.remote / "DEPLOYED.json").exists()
    assert not (rd.remote / "marker.txt").exists()
    assert "nothing was changed" in r.stdout
    assert rd.staging_leftovers() == []


# --- rsync --delete never removes host-owned files -------------------------------------


@pytest.mark.skipif(REAL_RSYNC is None, reason="needs a real rsync")
def test_real_rsync_delete_keeps_host_owned_files(rd: RefDeploy) -> None:
    # A tracked directory called data/ below the root must ship (the old
    # unanchored 'data/' exclude silently dropped it).
    nested = rd.repo / "api" / "ownchart" / "ingest" / "data"
    nested.mkdir(parents=True)
    (nested / "cvx_codes.json").write_text("{}\n")
    rd.commit("nested data dir")

    host_owned = {
        "data/postgres/PG_VERSION": "18\n",
        "data/evidence/doc.pdf": "evidence\n",
        "data-demo/postgres/PG_VERSION": "18\n",
        "infra/.env.demo": "POSTGRES_PASSWORD=hostdemo\n",
        "infra/config.yaml": "instance:\n  name: host\n",
        "DEPLOYED.json": '{"sha":"old"}\n',
        "DEPLOY_HISTORY.jsonl": '{"sha":"old"}\n',
    }
    for rel, body in host_owned.items():
        p = rd.remote / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    leaked = ["infra/deploy.env", "infra/.env.demo.bak", "docs/DEVELOPMENT_LOG.md", "stale.py"]
    for rel in leaked:
        p = rd.remote / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("left over from a working-tree deploy\n")

    assert REAL_RSYNC is not None
    r = rd.deploy(REAL_RSYNC=REAL_RSYNC)
    assert r.returncode == 0, r.stderr

    for rel, body in host_owned.items():
        if rel in ("DEPLOYED.json", "DEPLOY_HISTORY.jsonl"):
            continue
        assert (rd.remote / rel).read_text() == body, rel
    # .env survives; the deploy only refreshes keys in it.
    assert f"POSTGRES_PASSWORD={DB_PASSWORD}" in (rd.remote / "infra" / ".env").read_text()
    history = (rd.remote / "DEPLOY_HISTORY.jsonl").read_text().splitlines()
    assert history[0] == '{"sha":"old"}'
    assert json.loads(history[1])["sha"] == rd.record()["sha"]
    for rel in leaked:
        assert not (rd.remote / rel).exists(), rel
    assert (rd.remote / "api" / "ownchart" / "ingest" / "data" / "cvx_codes.json").exists()
    assert (rd.remote / "marker.txt").read_text() == "head\n"
    assert not (rd.remote / "anthropic_dev_key.txt").exists()
    # The staging dir is mktemp 0700; rsync -a must not copy that onto the host.
    assert stat.S_IMODE(rd.remote.stat().st_mode) == 0o755


@pytest.mark.skipif(REAL_RSYNC is None, reason="needs a real rsync")
def test_real_rsync_keeps_symlinked_data_dirs(rd: RefDeploy, tmp_path: Path) -> None:
    # data dirs on a bigger disk are often symlinks; --delete must keep the link.
    target = tmp_path / "bigdisk"
    (target / "postgres").mkdir(parents=True)
    (target / "postgres" / "PG_VERSION").write_text("18\n")
    shutil.rmtree(rd.remote / "data")
    (rd.remote / "data").symlink_to(target)
    (rd.remote / "data-demo").symlink_to(target)
    assert REAL_RSYNC is not None
    r = rd.deploy(REAL_RSYNC=REAL_RSYNC)
    assert r.returncode == 0, r.stderr
    for name in ("data", "data-demo"):
        assert (rd.remote / name).is_symlink(), name
    assert (target / "postgres" / "PG_VERSION").read_text() == "18\n"


def test_missing_host_config_yaml_warns_but_deploys(rd: RefDeploy) -> None:
    r = rd.deploy()
    assert r.returncode == 0, r.stderr
    assert "infra/config.yaml is missing" in r.stderr


def test_present_host_config_yaml_no_warning(rd: RefDeploy) -> None:
    (rd.remote / "infra" / "config.yaml").write_text("instance:\n  name: host\n")
    r = rd.deploy()
    assert r.returncode == 0, r.stderr
    assert "config.yaml is missing" not in r.stderr
    assert (rd.remote / "infra" / "config.yaml").read_text() == "instance:\n  name: host\n"


# --- record failure, secrets -----------------------------------------------------------


def test_record_failure_fails_deploy_after_smoke(rd: RefDeploy) -> None:
    # A directory in DEPLOYED.json's place makes the record write fail.
    (rd.remote / "DEPLOYED.json").mkdir()
    r = rd.deploy()
    assert r.returncode != 0
    assert "unrecorded" in r.stderr
    assert any(e.startswith("CURL_READYZ") for e in rd.events())
    assert "deploy complete" not in r.stdout


def test_secrets_stay_out_of_argv_logs_and_record(rd: RefDeploy) -> None:
    r = rd.deploy()
    assert r.returncode == 0, r.stderr
    everything = (
        r.stdout
        + r.stderr
        + rd.log("ssh_argv.log")
        + rd.log("rsync_argv.log")
        + rd.log("docker_argv.log")
        + rd.log("rsync_tree.txt")
        + (rd.remote / "DEPLOYED.json").read_text()
        + (rd.remote / "DEPLOY_HISTORY.jsonl").read_text()
    )
    for secret in SECRETS:
        assert secret not in everything
    # The key still reaches the host .env over ssh stdin.
    assert f"ANTHROPIC_API_KEY={ANTHROPIC_KEY}" in (rd.remote / "infra" / ".env").read_text()


# --- deploy-demo.sh ----------------------------------------------------------------------


@pytest.fixture
def demo(tmp_path: Path) -> DemoDeploy:
    d = DemoDeploy(tmp_path)
    (d.repo / "Working Docs").mkdir()
    (d.repo / "Working Docs" / "phi-notes.md").write_text("real patient notes\n")
    (d.repo / "infra" / "config.yaml").write_text("instance:\n  name: local\n")
    return d


def test_demo_ships_staged_tree_env_by_name_and_records(demo: DemoDeploy) -> None:
    r = demo.run_demo()
    assert r.returncode == 0, r.stderr
    main = git(demo.repo, "rev-parse", "main")
    shipped = demo.log("rsync_tree.txt").splitlines()
    assert "./infra/deploy-demo.sh" in shipped
    for local_only in (
        "./Working Docs/phi-notes.md",
        "./infra/.env.demo",
        "./infra/config.yaml",
        "./anthropic_dev_key.txt",
    ):
        assert local_only not in shipped
    assert (demo.remote / "infra" / ".env.demo").read_text() == "POSTGRES_PASSWORD=demo\n"
    rec = json.loads((demo.remote / "DEPLOYED.json").read_text())
    assert rec["sha"] == main and rec["ref"] == "main" and rec["script"] == "deploy-demo.sh"
    assert rec["images_built"] is True


def test_demo_ref_deploys_that_commit(demo: DemoDeploy) -> None:
    old = git(demo.repo, "rev-parse", "HEAD")
    (demo.repo / "only-in-new.txt").write_text("new\n")
    demo.commit("newer")
    r = demo.run_demo("--ref", old)
    assert r.returncode == 0, r.stderr
    assert not (demo.remote / "only-in-new.txt").exists()
    assert json.loads((demo.remote / "DEPLOYED.json").read_text())["sha"] == old


@pytest.mark.parametrize("dirt", ["tracked", "untracked"])
def test_demo_dirty_tree_refuses_before_host(demo: DemoDeploy, dirt: str) -> None:
    if dirt == "tracked":
        (demo.repo / "infra" / "deploy-demo.sh").write_text(
            (demo.repo / "infra" / "deploy-demo.sh").read_text() + "\n# edit\n"
        )
    else:
        (demo.repo / "stray.md").write_text("x\n")
    r = demo.run_demo()
    assert r.returncode != 0
    assert "not clean" in r.stderr
    assert demo.log("ssh_argv.log") == ""
    assert demo.log("rsync_argv.log") == ""
    assert demo.events() == []


@pytest.mark.parametrize("ref", ["nope", "-n", "$(id)"])
def test_demo_bad_ref_fails_closed(demo: DemoDeploy, ref: str) -> None:
    r = demo.run_demo("--ref", ref)
    assert r.returncode != 0
    assert demo.log("ssh_argv.log") == ""


@pytest.mark.parametrize("flag", ["--logs", "--down"])
def test_demo_logs_and_down_work_on_dirty_tree(demo: DemoDeploy, flag: str) -> None:
    (demo.repo / "stray.md").write_text("x\n")
    r = demo.run_demo(flag)
    assert r.returncode == 0, r.stderr
    assert demo.events() == [f"COMPOSE_{flag.lstrip('-')}"]


def test_demo_staging_dir_cleaned_on_failure(demo: DemoDeploy, tmp_path: Path) -> None:
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    r = demo.run_demo(TMPDIR=str(tmpdir), FAKE_MIGRATE_FAIL="1")
    assert r.returncode != 0
    assert demo.log("rsync_sources.log").startswith(str(tmpdir))
    assert list(tmpdir.glob("ownchart-deploy.*")) == []


@pytest.mark.skipif(REAL_RSYNC is None, reason="needs a real rsync")
def test_demo_real_rsync_keeps_host_owned_files(demo: DemoDeploy) -> None:
    keep = {
        "data-demo/postgres/PG_VERSION": "18\n",
        "infra/config.yaml": "instance:\n  name: demo-host\n",
        "infra/.env": "UNRELATED=1\n",
    }
    for rel, body in keep.items():
        p = demo.remote / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    (demo.remote / "infra" / "deploy.env").write_text("leaked\n")
    assert REAL_RSYNC is not None
    r = demo.run_demo(REAL_RSYNC=REAL_RSYNC)
    assert r.returncode == 0, r.stderr
    for rel, body in keep.items():
        assert (demo.remote / rel).read_text() == body, rel
    assert not (demo.remote / "infra" / "deploy.env").exists()
    assert (demo.remote / "infra" / ".env.demo").read_text() == "POSTGRES_PASSWORD=demo\n"
