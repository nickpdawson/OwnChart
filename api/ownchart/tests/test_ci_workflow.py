"""Pin the trigger, permission and pinning rules in .github/workflows/ci.yml.

CI must run on a push to any branch (workers push feature branches and need a
green tip before review), must not run on tag pushes (release.yml verifies the
tagged commit's earlier branch run instead), and must keep read-only
permissions and SHA-pinned actions.

PyYAML reads the bare key `on` as the boolean True (YAML 1.1), so the trigger
block is looked up under both keys.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
CI_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_PATH = REPO_ROOT / ".github" / "workflows" / "release.yml"

SHA_PIN = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")

# ownchart/tests is copied into the api image, where the repo's .github/ is absent.
pytestmark = pytest.mark.skipif(
    not CI_PATH.is_file(), reason="workflow files are only present in a repo checkout"
)


def _load(path: Path) -> dict:
    data = yaml.safe_load(path.read_text())
    assert isinstance(data, dict), f"{path.name} did not parse to a mapping"
    return data


def _triggers(workflow: dict) -> dict:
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


def _push_runs_for_branch(push: dict, branch: str) -> bool:
    """Evaluate a push trigger's branch filters for one branch name."""
    if "branches" in push:
        return any(_glob_to_regex(p).match(branch) for p in push["branches"])
    if "branches-ignore" in push:
        return not any(_glob_to_regex(p).match(branch) for p in push["branches-ignore"])
    # Only tag filters set: branch pushes do not run.
    if "tags" in push or "tags-ignore" in push:
        return False
    return True


def _push_runs_for_tag(push: dict, tag: str) -> bool:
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
def ci() -> dict:
    return _load(CI_PATH)


@pytest.fixture(scope="module")
def push(ci: dict) -> dict:
    push = _triggers(ci).get("push")
    assert isinstance(push, dict), "ci.yml must define a push trigger with filters"
    return push


def test_ci_yaml_parses_with_jobs(ci: dict) -> None:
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
def test_push_runs_on_any_branch(push: dict, branch: str) -> None:
    assert _push_runs_for_branch(push, branch), f"push to {branch!r} would not run CI"


def test_push_is_not_limited_to_dev_and_main(push: dict) -> None:
    assert push.get("branches") != ["dev", "main"]
    assert "branches-ignore" not in push


@pytest.mark.parametrize("tag", ["v0.1.0-beta3", "v1.0.0", "backup/main-pre-beta3-20261206"])
def test_tag_push_does_not_run_ci(push: dict, tag: str) -> None:
    assert not _push_runs_for_tag(push, tag), f"tag {tag!r} would double-run CI"


def test_pull_request_targets_dev_and_main_only(ci: dict) -> None:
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


def test_permissions_are_read_only(ci: dict) -> None:
    assert ci["permissions"] == {"contents": "read"}
    for name, job in ci["jobs"].items():
        perms = job.get("permissions", {})
        assert isinstance(perms, dict), f"job {name} permissions must be explicit"
        for scope, level in perms.items():
            assert level in ("read", "none"), f"job {name} grants {scope}: {level}"


def test_concurrency_cancels_per_ref_except_dev_and_main(ci: dict) -> None:
    conc = ci["concurrency"]
    assert "github.ref" in conc["group"]
    cancel = conc["cancel-in-progress"]
    # Feature branches cancel superseded runs; dev and main runs always finish
    # so any of their commits can be tagged and pass release.yml verify-ci.
    assert cancel == ("${{ github.ref != 'refs/heads/dev' && github.ref != 'refs/heads/main' }}")


def test_all_actions_pinned_by_sha(ci: dict) -> None:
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
