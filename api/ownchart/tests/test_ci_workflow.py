"""Pin the trigger, permission and pinning rules in .github/workflows/ci.yml.

CI must run on a push to any branch (workers push feature branches and need a
green tip before review), must not run on tag pushes (release.yml verifies the
tagged commit's earlier branch run instead), and must keep read-only
permissions and SHA-pinned actions.

PyYAML reads the bare key `on` as the boolean True (YAML 1.1), so the trigger
block is looked up under both keys.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
CI_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_PATH = REPO_ROOT / ".github" / "workflows" / "release.yml"

# A parsed workflow, job or step mapping.
Yaml = dict[Any, Any]  # keys are Any: PyYAML reads a bare `on` as True

SHA_PIN = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")

# ownchart/tests is copied into the api image, where the repo's .github/ is absent.
pytestmark = pytest.mark.skipif(
    not CI_PATH.is_file(), reason="workflow files are only present in a repo checkout"
)


def _load(path: Path) -> Yaml:
    data: Yaml = yaml.safe_load(path.read_text())
    assert isinstance(data, dict), f"{path.name} did not parse to a mapping"
    return data


def _triggers(workflow: Yaml) -> Yaml:
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict), "workflow `on:` must be a mapping"
    return triggers


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """GitHub filter glob: `**` matches anything, `*` anything but `/`, `?` one char."""
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append(".")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def _push_runs_for_branch(push: Yaml, branch: str) -> bool:
    """Evaluate a push trigger's branch filters for one branch name."""
    if "branches" in push:
        return any(_glob_to_regex(p).match(branch) for p in push["branches"])
    if "branches-ignore" in push:
        return not any(_glob_to_regex(p).match(branch) for p in push["branches-ignore"])
    # Only tag filters set: branch pushes do not run.
    if "tags" in push or "tags-ignore" in push:
        return False
    return True


def _push_runs_for_tag(push: Yaml, tag: str) -> bool:
    """Evaluate a push trigger's tag filters for one tag name."""
    if "tags" in push:
        return any(_glob_to_regex(p).match(tag) for p in push["tags"])
    if "tags-ignore" in push:
        return not any(_glob_to_regex(p).match(tag) for p in push["tags-ignore"])
    # Only branch filters set: tag pushes do not run.
    if "branches" in push or "branches-ignore" in push:
        return False
    return True


@pytest.fixture(scope="module")
def ci() -> Yaml:
    return _load(CI_PATH)


@pytest.fixture(scope="module")
def push(ci: Yaml) -> Yaml:
    push = _triggers(ci).get("push")
    assert isinstance(push, dict), "ci.yml must define a push trigger with filters"
    return push


def test_ci_yaml_parses_with_jobs(ci: Yaml) -> None:
    assert ci.get("name") == "CI"
    assert set(ci["jobs"]) >= {"api-tests", "web-build", "dep-audit"}


@pytest.mark.parametrize(
    "branch",
    [
        "dev",
        "main",
        "ops/5-ci-every-branch",
        "feat/35-foo",
        "fix/24-timeline-corrections",
        "spike/32-ios27/sub",
        "beta-3",
    ],
)
def test_push_runs_on_any_branch(push: Yaml, branch: str) -> None:
    assert _push_runs_for_branch(push, branch), f"push to {branch!r} would not run CI"


def test_push_is_not_limited_to_dev_and_main(push: Yaml) -> None:
    assert push.get("branches") != ["dev", "main"]
    assert "branches-ignore" not in push


@pytest.mark.parametrize("tag", ["v0.1.0-beta3", "v1.0.0", "backup/main-pre-beta3-20261206"])
def test_tag_push_does_not_run_ci(push: Yaml, tag: str) -> None:
    assert not _push_runs_for_tag(push, tag), f"tag {tag!r} would double-run CI"


def test_pull_request_targets_dev_and_main_only(ci: Yaml) -> None:
    pr = _triggers(ci).get("pull_request")
    assert isinstance(pr, dict)
    assert sorted(pr["branches"]) == ["dev", "main"]


def test_filter_helper_rejects_a_dev_main_only_trigger() -> None:
    # Guards the helper itself: the old trigger must fail the new requirement.
    old = {"branches": ["dev", "main"]}
    assert not _push_runs_for_branch(old, "ops/5-ci-every-branch")
    assert _push_runs_for_branch(old, "dev")
    # A single `*` does not cross `/`, so it would miss feature branches.
    assert not _push_runs_for_branch({"branches": ["*"]}, "feat/35-foo")
    # A bare push trigger with no filters would run on tags too.
    assert _push_runs_for_tag({}, "v1.0.0")


def test_permissions_are_read_only(ci: Yaml) -> None:
    assert ci["permissions"] == {"contents": "read"}
    for name, job in ci["jobs"].items():
        perms = job.get("permissions", {})
        assert isinstance(perms, dict), f"job {name} permissions must be explicit"
        for scope, level in perms.items():
            assert level in ("read", "none"), f"job {name} grants {scope}: {level}"


def test_concurrency_cancels_per_ref_except_dev_and_main(ci: Yaml) -> None:
    conc = ci["concurrency"]
    assert "github.ref" in conc["group"]
    cancel = conc["cancel-in-progress"]
    # Feature branches cancel superseded runs; dev and main runs always finish
    # so any of their commits can be tagged and pass release.yml verify-ci.
    assert cancel == ("${{ github.ref != 'refs/heads/dev' && github.ref != 'refs/heads/main' }}")


def test_all_actions_pinned_by_sha(ci: Yaml) -> None:
    uses = [
        step["uses"]
        for job in ci["jobs"].values()
        for step in job.get("steps", [])
        if "uses" in step
    ]
    assert uses, "expected at least one action"
    for ref in uses:
        assert SHA_PIN.match(ref), f"action not pinned to a commit SHA: {ref}"


def test_release_verify_ci_still_queries_ci_yml_by_sha() -> None:
    release = _load(RELEASE_PATH)
    tag_push = _triggers(release)["push"]
    assert tag_push.get("tags") == ["v*"]
    script = release["jobs"]["verify-ci"]["steps"][0]["run"]
    assert "actions/workflows/ci.yml/runs?head_sha=${SHA}" in script
    assert CI_PATH.name == "ci.yml"


# --- ownchart#6: quality and migration gates ---------------------------------

COMPOSE_PATH = REPO_ROOT / "infra" / "docker-compose.yml"
API_ROOT = REPO_ROOT / "api"


def _step_runs(job: Yaml) -> list[str]:
    return [step.get("run", "") for step in job.get("steps", [])]


def _step(job: Yaml, name: str) -> Yaml:
    steps: list[Yaml] = job.get("steps", [])
    for step in steps:
        if step.get("name") == name:
            return step
    raise AssertionError(f"no step named {name!r}")


def test_quality_and_migration_jobs_exist(ci: Yaml) -> None:
    assert set(ci["jobs"]) >= {"api-lint", "alembic-check"}


def test_no_job_or_step_is_allowed_to_fail(ci: Yaml) -> None:
    for name, job in ci["jobs"].items():
        assert "continue-on-error" not in job, f"job {name} may not soft-fail"
        for step in job.get("steps", []):
            assert "continue-on-error" not in step, f"{name}: {step.get('name')} soft-fails"


def test_web_build_lints_and_typechecks_before_building(ci: Yaml) -> None:
    runs = [r.strip() for r in _step_runs(ci["jobs"]["web-build"]) if r]
    assert runs == ["npm ci", "npm run lint", "npm run typecheck", "npm run build"]
    scripts = json.loads((REPO_ROOT / "web" / "package.json").read_text())["scripts"]
    assert scripts["lint"] == "next lint"
    assert scripts["typecheck"] == "tsc --noEmit"


def test_alembic_check_uses_the_compose_postgres_image(ci: Yaml) -> None:
    job = ci["jobs"]["alembic-check"]
    assert job["permissions"] == {"contents": "read"}
    service = job["services"]["postgres"]
    compose = yaml.safe_load(COMPOSE_PATH.read_text())
    # Compose pins `pgvector/pgvector:<x.y.z>-pg16-bookworm@sha256:...`
    # (ownchart#47). CI runs the exact same ref, digest included, so the
    # migrations are proven on the image production runs (ownchart#103).
    compose_image = compose["services"]["postgres"]["image"]
    ci_image = service["image"]
    assert ci_image == compose_image
    assert re.fullmatch(r"pgvector/pgvector:[^@\s]+@sha256:[0-9a-f]{64}", ci_image)
    options = service["options"]
    assert "--health-cmd" in options and "pg_isready" in options
    assert "--health-retries" in options


DEPENDABOT_PATH = REPO_ROOT / ".github" / "dependabot.yml"


def _dependabot_dirs(ecosystem: str) -> set[str]:
    config = _load(DEPENDABOT_PATH)
    assert config["version"] == 2
    dirs: set[str] = set()
    for entry in config["updates"]:
        if entry["package-ecosystem"] != ecosystem:
            continue
        # v2 takes either `directory` or `directories`, never both.
        assert ("directory" in entry) != ("directories" in entry), entry
        dirs.update(entry.get("directories") or [entry["directory"]])
        assert entry["schedule"]["interval"] == "weekly"
        assert entry["commit-message"]["prefix"]
    return dirs


@pytest.mark.parametrize(
    ("ecosystem", "directories", "files"),
    [
        ("docker", {"/api", "/web"}, ["api/Dockerfile", "web/Dockerfile"]),
        (
            "docker-compose",
            {"/infra"},
            ["infra/docker-compose.yml", "infra/docker-compose.demo.yml"],
        ),
        ("pip", {"/api"}, ["api/uv.lock"]),
        ("npm", {"/web"}, ["web/package-lock.json"]),
        ("github-actions", {"/"}, [".github/workflows/ci.yml"]),
    ],
)
def test_dependabot_covers_every_pinned_ecosystem(
    ecosystem: str, directories: set[str], files: list[str]
) -> None:
    # The image digests pinned in ownchart#47 only move if Dependabot watches
    # the Dockerfiles and the compose files (ownchart#103).
    assert _dependabot_dirs(ecosystem) == directories
    for name in files:
        assert (REPO_ROOT / name).is_file(), name
    if ecosystem == "docker-compose":
        # dependabot-core docker_compose FILENAME_REGEX: the demo file counts.
        compose_name = re.compile(r"(docker-)?compose(-[\w]+)?(\.[\w-]+)?\.ya?ml", re.I)
        for name in files:
            assert compose_name.fullmatch(Path(name).name), name


def test_dependabot_holds_back_image_jumps_ci_cannot_catch() -> None:
    # ci.yml builds no images, so a python minor or node/redis/pgvector major
    # bump would pass CI and fail on deploy. Those stay manual.
    held: dict[str, set[str]] = {}
    for entry in _load(DEPENDABOT_PATH)["updates"]:
        for rule in entry.get("ignore", []):
            held.setdefault(rule["dependency-name"], set()).update(rule["update-types"])
    major, minor = "version-update:semver-major", "version-update:semver-minor"
    assert {major, minor} <= held["python"]
    assert {major, minor} <= held["astral-sh/uv"]
    for name in ("node", "redis", "pgvector/pgvector"):
        assert major in held[name], name


def test_alembic_check_database_url_matches_the_service(ci: Yaml) -> None:
    job = ci["jobs"]["alembic-check"]
    env = job["services"]["postgres"]["env"]
    url = job["env"]["OWNCHART_DATABASE_URL"]
    expected = (
        f"postgresql+asyncpg://{env['POSTGRES_USER']}:{env['POSTGRES_PASSWORD']}"
        f"@127.0.0.1:5432/{env['POSTGRES_DB']}"
    )
    assert url == expected
    assert "5432:5432" in job["services"]["postgres"]["ports"]
    # env.py replaces alembic.ini's URL with Settings.database_url.
    env_py = (API_ROOT / "alembic" / "env.py").read_text()
    assert 'set_main_option("sqlalchemy.url", get_settings().database_url)' in env_py


def test_alembic_check_steps_gate_heads_upgrade_and_current(ci: Yaml) -> None:
    job = ci["jobs"]["alembic-check"]
    heads = _step(job, "Require exactly one alembic head")["run"]
    assert "alembic heads" in heads
    assert "grep -c '(head)'" in heads
    assert "-ne 1 ]" in heads
    assert "alembic current" in _step(job, "Database starts empty")["run"]
    assert (
        _step(job, "alembic upgrade head")["run"].strip() == "uv run --frozen alembic upgrade head"
    )
    current = _step(job, "alembic current is the single head")["run"]
    assert "awk 'NR == 1 {print $1}'" in current
    assert '[ "${rev}" != "${ALEMBIC_HEAD}" ]' in current
    assert '[ "${lines}" -ne 1 ]' in current


def test_migration_graph_has_one_head_today() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(API_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_ROOT / "alembic"))
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1, f"alembic has {len(heads)} heads: {heads}"


def test_api_lint_checks_out_full_history_and_runs_both_tools(ci: Yaml) -> None:
    job = ci["jobs"]["api-lint"]
    assert job["permissions"] == {"contents": "read"}
    checkout = job["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["fetch-depth"] == 0
    ruff = _step(job, "Ruff (head + base)")["run"]
    assert ruff.count("check . --output-format=json --exit-zero") == 2
    mypy = _step(job, "Mypy (head + base)")["run"]
    assert '"${mypy}" ownchart' in mypy
    assert "-gt 1 ]" in mypy  # a mypy crash (exit 2) fails the job
    assert _step(job, "Fail on new ruff or mypy findings")["shell"] == "python {0}"
    # The runner resolves a shell program on PATH only; the venv goes there first.
    names = [step.get("name") for step in job["steps"]]
    assert names.index("Put the api venv on PATH") < names.index(
        "Fail on new ruff or mypy findings"
    )
    path_step = _step(job, "Put the api venv on PATH")["run"]
    assert path_step.strip() == 'echo "${GITHUB_WORKSPACE}/api/.venv/bin" >> "${GITHUB_PATH}"'


def test_api_lint_base_resolution_covers_each_event(ci: Yaml) -> None:
    script = _step(ci["jobs"]["api-lint"], "Resolve base commit")["run"]
    assert "pull_request)" in script and "git rev-parse HEAD^1" in script
    assert "0000000000000000000000000000000000000000" in script
    assert 'git cat-file -e "${BEFORE}^{commit}"' in script
    assert "git merge-base HEAD origin/dev" in script
    assert 'git worktree add --detach "${RUNNER_TEMP}/base"' in script
    # Event fields arrive through env, never interpolated into the script.
    assert "${{" not in script


# The comparison step is a Python program inside ci.yml. Run the real thing
# against a throwaway git repo and hand-made tool output.


GIT = shutil.which("git") or "git"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed git binary, test-owned args
        [GIT, "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _ruff_json(root: Path, items: Findings) -> str:
    return json.dumps([{"filename": str(root / f), "code": c} for f, c in items])


def _mypy_txt(items: Findings) -> str:
    lines = [f"{f}:{i + 1}: error: Something is wrong  [{c}]" for i, (f, c) in enumerate(items)]
    lines.append("ownchart/a.py:9: note: See https://example.invalid for more")
    return "\n".join(lines) + "\n"


Findings = Sequence[tuple[str, str | None]]


class Ratchet:
    """Runs the comparison step against hand-made tool output."""

    def __init__(self, repo: Path, run: Callable[..., subprocess.CompletedProcess[str]]) -> None:
        self.repo = repo
        self._run = run

    def __call__(
        self,
        base_ruff: Findings,
        head_ruff: Findings,
        base_mypy: Findings | None = None,
        head_mypy: Findings | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return self._run(base_ruff, head_ruff, base_mypy, head_mypy)


@pytest.fixture
def ratchet(ci: Yaml, tmp_path: Path) -> Ratchet:
    script = _step(ci["jobs"]["api-lint"], "Fail on new ruff or mypy findings")["run"]
    repo = tmp_path / "ws"
    (repo / "api" / "ownchart").mkdir(parents=True)
    (repo / "api" / "ownchart" / "a.py").write_text("x = 1\n")
    (repo / "api" / "ownchart" / "gone.py").write_text("y = 2\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")
    runner_temp = tmp_path / "rt"
    (runner_temp / "lint").mkdir(parents=True)
    (runner_temp / "base" / "api").mkdir(parents=True)

    def run(
        base_ruff: Findings,
        head_ruff: Findings,
        base_mypy: Findings | None,
        head_mypy: Findings | None,
    ) -> subprocess.CompletedProcess[str]:
        lint = runner_temp / "lint"
        (lint / "ruff-base.json").write_text(_ruff_json(runner_temp / "base" / "api", base_ruff))
        (lint / "ruff-head.json").write_text(_ruff_json(repo / "api", head_ruff))
        (lint / "mypy-base.txt").write_text(_mypy_txt(base_mypy or []))
        (lint / "mypy-head.txt").write_text(_mypy_txt(head_mypy or []))
        env = {
            **os.environ,
            "GITHUB_WORKSPACE": str(repo),
            "RUNNER_TEMP": str(runner_temp),
            "BASE_SHA": base_sha,
        }
        return subprocess.run(  # noqa: S603 - the ci.yml step under test
            [sys.executable, "-c", script], cwd=repo, env=env, capture_output=True, text=True
        )

    return Ratchet(repo, run)


def test_ratchet_passes_when_nothing_changes(ratchet: Ratchet) -> None:
    debt = [("ownchart/a.py", "E501"), ("ownchart/a.py", "E501")]
    result = ratchet(debt, debt, debt, debt)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "No new ruff or mypy findings" in result.stdout


def test_ratchet_fails_on_a_new_ruff_finding(ratchet: Ratchet) -> None:
    result = ratchet([("ownchart/a.py", "E501")], [("ownchart/a.py", "E501")] * 2)
    assert result.returncode == 1
    assert "::error file=api/ownchart/a.py::ruff E501: 1 → 2" in result.stdout


def test_ratchet_fails_on_a_new_file_with_findings(ratchet: Ratchet) -> None:
    result = ratchet([], [("ownchart/new.py", "F401")])
    assert result.returncode == 1
    assert "ruff F401: 0 → 1 in api/ownchart/new.py" in result.stdout


def test_ratchet_fails_on_a_new_mypy_error(ratchet: Ratchet) -> None:
    result = ratchet(
        [],
        [],
        [("ownchart/a.py", "no-untyped-def")],
        [
            ("ownchart/a.py", "no-untyped-def"),
            ("ownchart/a.py", "arg-type"),
        ],
    )
    assert result.returncode == 1
    assert "mypy arg-type: 0 → 1" in result.stdout
    assert "no-untyped-def:" not in result.stdout


def test_ratchet_counts_a_syntax_error_as_new(ratchet: Ratchet) -> None:
    # ruff 0.15 reports a parse failure as invalid-syntax; older ones used null.
    result = ratchet([], [("ownchart/a.py", "invalid-syntax")])
    assert result.returncode == 1
    assert "ruff invalid-syntax: 0 → 1" in result.stdout
    result = ratchet([], [("ownchart/a.py", None)])
    assert result.returncode == 1
    assert "ruff syntax-error: 0 → 1" in result.stdout


def test_ratchet_nets_a_fix_against_a_new_finding_of_the_same_rule(ratchet: Ratchet) -> None:
    # Same (file, rule) count: one E501 fixed, another added elsewhere in the file.
    result = ratchet([("ownchart/a.py", "E501")], [("ownchart/a.py", "E501")])
    assert result.returncode == 0


def test_ratchet_follows_renames_and_ignores_deleted_files(ratchet: Ratchet) -> None:
    repo = ratchet.repo
    _git(repo, "mv", "api/ownchart/a.py", "api/ownchart/renamed.py")
    _git(repo, "rm", "-q", "api/ownchart/gone.py")
    _git(repo, "commit", "-qm", "rename and delete")
    base_ruff = [("ownchart/a.py", "E501"), ("ownchart/gone.py", "F401")]
    head_ruff = [("ownchart/renamed.py", "E501")]
    base_mypy = [("ownchart/a.py", "no-untyped-def")]
    head_mypy = [("ownchart/renamed.py", "no-untyped-def")]
    result = ratchet(base_ruff, head_ruff, base_mypy, head_mypy)
    assert result.returncode == 0, result.stdout + result.stderr


def test_ratchet_follows_a_rename_to_a_non_ascii_path(ratchet: Ratchet) -> None:
    repo = ratchet.repo
    _git(repo, "mv", "api/ownchart/a.py", "api/ownchart/héllo.py")
    _git(repo, "commit", "-qm", "non-ascii rename")
    result = ratchet([("ownchart/a.py", "E501")], [("ownchart/héllo.py", "E501")])
    assert result.returncode == 0, result.stdout + result.stderr


# The alembic `current` gate, run with a stub `uv` that prints canned output.


@pytest.mark.parametrize(
    ("current", "ok"),
    [
        ("0057_x (head)", True),
        ("0057_x (head) (mergepoint)", True),
        ("0056_y", False),
        ("0057_x (head)\n0058_z (head)", False),
        ("", False),
    ],
)
def test_alembic_current_gate(ci: Yaml, tmp_path: Path, current: str, ok: bool) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not available")
    script = _step(ci["jobs"]["alembic-check"], "alembic current is the single head")["run"]
    stub = tmp_path / "uv"
    (tmp_path / "out.txt").write_text(current + ("\n" if current else ""))
    stub.write_text(f'#!/bin/sh\ncat "{tmp_path / "out.txt"}"\n')
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "ALEMBIC_HEAD": "0057_x"}
    result = subprocess.run(  # noqa: S603 - bash running the ci.yml step under test
        [bash, "-c", script], env=env, capture_output=True, text=True
    )
    assert (result.returncode == 0) is ok, result.stdout + result.stderr


# The mypy step under the runner's default `bash -e`, with a stub mypy.


@pytest.mark.parametrize(("exit_code", "ok"), [(0, True), (1, True), (2, False)])
def test_mypy_step_survives_findings_and_fails_on_a_crash(
    ci: Yaml, tmp_path: Path, exit_code: int, ok: bool
) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not available")
    script = _step(ci["jobs"]["api-lint"], "Mypy (head + base)")["run"]
    workspace = tmp_path / "ws"
    venv_bin = workspace / "api" / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    runner_temp = tmp_path / "rt"
    (runner_temp / "lint").mkdir(parents=True)
    (runner_temp / "base" / "api").mkdir(parents=True)
    stub = venv_bin / "mypy"
    stub.write_text(
        "#!/bin/sh\n"
        '[ "$1" = --version ] && { echo "mypy stub"; exit 0; }\n'
        'echo "ownchart/a.py:1: error: x  [misc]"\n'
        f"exit {exit_code}\n"
    )
    stub.chmod(0o755)
    env = {**os.environ, "GITHUB_WORKSPACE": str(workspace), "RUNNER_TEMP": str(runner_temp)}
    result = subprocess.run(  # noqa: S603 - bash running the ci.yml step under test
        [bash, "-e", "-c", script],
        cwd=workspace / "api",
        env=env,
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) is ok, result.stdout + result.stderr
    if ok:
        assert (runner_temp / "lint" / "mypy-base.txt").read_text().startswith("ownchart/a.py")


# --- ownchart#86, #24, #27, #28, #23, #105: live-Postgres suites ---------------

PG_LOCK_STEP = "Live-Postgres tests"
PG_LOCK_TESTS = "ownchart/tests/test_pg_advisory_locks.py"
# Every live-Postgres file. Each skips without a database, so a file that is
# not listed here never runs anywhere.
PG_LIVE_TESTS = (
    PG_LOCK_TESTS,
    "ownchart/tests/test_timeline_corrections_pg.py",
    "ownchart/tests/test_cross_record_authz_pg.py",
    "ownchart/tests/test_audit_acceptance_scenarios.py",
    "ownchart/tests/test_ask_absent_item_honesty_pg.py",
)
LIVE_GATE = 'os.environ.get("OWNCHART_LIVE_PG_TESTS") == "1"'
DATABASE_GATE = 'os.environ.get("OWNCHART_DATABASE_URL", "")'
# A file can share the gate by importing LIVE and DATABASE_URL from a
# gated file (test_audit_acceptance_scenarios.py reuses the authz
# matrix's fixtures this way).
SHARED_GATE = re.compile(
    r"from ownchart\.tests\.(test_\w+) import\s*(\([^)]*\)|[^\n]*)", re.S,
)


def _gate_source(text: str) -> str | None:
    """The text that holds this file's live-Postgres gate: the file
    itself, or the gated file it imports LIVE and DATABASE_URL from."""
    if LIVE_GATE in text:
        return text
    # Importing the gate (LIVE or DATABASE_URL, in any order) from a gated
    # file shares it. Importing only pure helpers does not.
    for name, names in SHARED_GATE.findall(text):
        if not re.search(r"\b(LIVE|DATABASE_URL)\b", names):
            continue
        path = API_ROOT / "ownchart" / "tests" / f"{name}.py"
        source = path.read_text() if path.exists() else ""
        if LIVE_GATE in source:
            return source
    return None


def _live_gated(text: str) -> bool:
    return _gate_source(text) is not None


def test_pg_lock_races_run_after_the_migration_gates(ci: Yaml) -> None:
    job = ci["jobs"]["alembic-check"]
    names = [step.get("name") for step in job["steps"]]
    assert names[-1] == PG_LOCK_STEP
    assert names.index("alembic upgrade head") < names.index(PG_LOCK_STEP)
    assert names.index("alembic current is the single head") < names.index(PG_LOCK_STEP)
    # Same job, so the same migrated pgvector service and database URL.
    assert job["env"]["OWNCHART_DATABASE_URL"].startswith("postgresql+asyncpg://")
    assert job["permissions"] == {"contents": "read"}


def test_pg_lock_step_enables_the_live_tests_and_fails_on_a_skip(ci: Yaml) -> None:
    step = _step(ci["jobs"]["alembic-check"], PG_LOCK_STEP)
    assert step["env"]["OWNCHART_LIVE_PG_TESTS"] == "1"
    assert "OWNCHART_SESSION_SECRET" not in step["env"]  # generated per run
    script = step["run"]
    assert "set -euo pipefail" in script
    listed = re.search(r"tests=\(\n(.*?)\n\s*\)", script, re.S)
    assert listed, "the step lists its test files in a bash array"
    assert tuple(listed.group(1).split()) == PG_LIVE_TESTS
    assert 'pytest "${tests[@]}" --collect-only -q' in script
    assert 'pytest "${tests[@]}" -v -rs' in script
    assert "openssl rand -hex 32" in script
    assert "${{" not in script
    for name in PG_LIVE_TESTS:
        gate = _gate_source((API_ROOT / name).read_text())
        assert gate is not None, name
        assert DATABASE_GATE in gate, name


def test_every_live_pg_test_file_runs_in_ci() -> None:
    """A file gated on OWNCHART_LIVE_PG_TESTS that the CI step does not
    list would skip in every job and never run."""
    gated = sorted(
        f"ownchart/tests/{p.name}"
        for p in (API_ROOT / "ownchart" / "tests").glob("test_*.py")
        if p.name != Path(__file__).name and _live_gated(p.read_text())
    )
    assert gated == sorted(PG_LIVE_TESTS)


def test_shared_gate_detection() -> None:
    gated = (
        "from ownchart.tests.test_cross_record_authz_pg import (  # noqa: F401\n"
        "    DATABASE_URL,\n    LIVE,\n    client,\n)\n"
    )
    assert _live_gated(gated)
    assert _live_gated("from ownchart.tests.test_cross_record_authz_pg import LIVE, DATABASE_URL\n")
    assert _live_gated("from ownchart.tests.test_cross_record_authz_pg import LIVE\n")
    helpers_only = "from ownchart.tests.test_cross_record_authz_pg import (\n    PROBES,\n)\n"
    assert not _live_gated(helpers_only)
    assert not _live_gated("from ownchart.tests.conftest import _synthetic_user\n")
    assert _live_gated('LIVE = os.environ.get("OWNCHART_LIVE_PG_TESTS") == "1"\n')
    assert not _live_gated("LIVE = True\n")


PYTEST_PASSED = (
    "ownchart/tests/test_pg_advisory_locks.py::test_a PASSED\n"
    "============================== 15 passed in 4.10s ==============================\n"
)
PYTEST_SKIPPED = (
    "ownchart/tests/test_pg_advisory_locks.py::test_a SKIPPED (live Postgres race tests need)\n"
    "SKIPPED [15] ownchart/tests/test_pg_advisory_locks.py: live Postgres race tests need\n"
    "============================== 15 skipped in 0.10s =============================\n"
)
PYTEST_PARTLY_SKIPPED = (
    "======================== 14 passed, 1 skipped in 4.00s ========================\n"
)
PYTEST_FAILED = "===== 1 failed, 14 passed in 4.00s =====\n"
PYTEST_SETUP_ERROR = "===== 14 passed, 1 error in 4.00s =====\n"
PYTEST_COLLECT_ERROR = "===== 1 error in 0.30s =====\n"
PYTEST_NOTHING = "===== no tests ran in 0.01s =====\n"


@pytest.mark.parametrize(
    ("output", "exit_code", "collected", "ok"),
    [
        (PYTEST_PASSED, 0, 15, True),
        (PYTEST_PASSED, 0, 16, False),  # a collected test did not pass
        (PYTEST_PASSED, 0, 0, False),  # nothing collected
        (PYTEST_SKIPPED, 0, 15, False),
        (PYTEST_PARTLY_SKIPPED, 0, 15, False),
        (PYTEST_FAILED, 1, 15, False),
        (PYTEST_SETUP_ERROR, 1, 15, False),
        (PYTEST_SETUP_ERROR, 0, 15, False),  # even if the exit code were 0
        (PYTEST_COLLECT_ERROR, 2, 0, False),
        (PYTEST_NOTHING, 0, 15, False),
    ],
)
def test_pg_lock_step_gate(
    ci: Yaml, tmp_path: Path, output: str, exit_code: int, collected: int, ok: bool
) -> None:
    bash = shutil.which("bash")
    if bash is None or shutil.which("openssl") is None:
        pytest.skip("bash and openssl needed")
    script = _step(ci["jobs"]["alembic-check"], PG_LOCK_STEP)["run"]
    (tmp_path / "out.txt").write_text(output)
    (tmp_path / "collect.txt").write_text(f"{PG_LOCK_TESTS}::test_a\n" * collected)
    stub = tmp_path / "uv"
    stub.write_text(
        "#!/bin/sh\n"
        'case "$*" in *--collect-only*) cat "'
        + str(tmp_path / "collect.txt")
        + '"; exit 0;; esac\n'
        f'cat "{tmp_path / "out.txt"}"\nexit {exit_code}\n'
    )
    stub.chmod(0o755)
    runner_temp = tmp_path / "rt"
    runner_temp.mkdir()
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(runner_temp),
    }
    result = subprocess.run(  # noqa: S603 - bash running the ci.yml step under test
        [bash, "-e", "-c", script], env=env, capture_output=True, text=True
    )
    assert (result.returncode == 0) is ok, result.stdout + result.stderr
