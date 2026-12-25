"""Pin the runtime stage of web/Dockerfile.

Next's standalone server.js listens on $HOSTNAME:$PORT. Docker sets HOSTNAME
to the container id unless the image sets it, so without HOSTNAME=0.0.0.0 in
the final stage the image's own HEALTHCHECK (a fetch to localhost:3000) never
connects and the container reports unhealthy whenever compose does not
override it. The same stage must keep running as a non-root user and keep
npm/npx/corepack stripped (release image scan, commit 0ca13fa).

ENV set in an earlier stage does not carry into a stage that starts with a
fresh `FROM <base>`, so every check reads the final stage only.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
DOCKERFILE = REPO_ROOT / "web" / "Dockerfile"

# ownchart/tests is copied into the api image, where web/ is absent.
pytestmark = pytest.mark.skipif(
    not DOCKERFILE.is_file(), reason="web/Dockerfile is only present in a repo checkout"
)


def _instructions(text: str) -> list[tuple[str, str]]:
    """(KEYWORD, args) per instruction, with comments dropped and `\\` lines joined."""
    out: list[tuple[str, str]] = []
    buf = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        buf += line
        keyword, _, args = buf.partition(" ")
        out.append((keyword.upper(), args.strip()))
        buf = ""
    if buf:
        keyword, _, args = buf.partition(" ")
        out.append((keyword.upper(), args.strip()))
    return out


def _final_stage(instructions: list[tuple[str, str]]) -> list[tuple[str, str]]:
    starts = [i for i, (kw, _) in enumerate(instructions) if kw == "FROM"]
    assert starts, "web/Dockerfile has no FROM"
    return instructions[starts[-1] :]


def _env(stage: list[tuple[str, str]]) -> dict[str, str]:
    env: dict[str, str] = {}
    for kw, args in stage:
        if kw != "ENV":
            continue
        tokens = shlex.split(args)
        if tokens and "=" not in tokens[0]:
            # Legacy form: ENV KEY value with spaces
            env[tokens[0]] = " ".join(tokens[1:])
            continue
        for token in tokens:
            key, _, value = token.partition("=")
            env[key] = value
    return env


@pytest.fixture(scope="module")
def final_stage() -> list[tuple[str, str]]:
    return _final_stage(_instructions(DOCKERFILE.read_text()))


def test_final_stage_is_the_runtime_stage(final_stage: list[tuple[str, str]]) -> None:
    from_args = final_stage[0][1].lower().split()
    assert from_args[-2:] == ["as", "runtime"], (
        f"final stage should be `runtime`, got FROM {final_stage[0][1]}"
    )
    cmds = [args for kw, args in final_stage if kw == "CMD"]
    assert cmds and "server.js" in cmds[-1], "runtime stage must run the standalone server.js"


def test_runtime_binds_all_interfaces_on_port_3000(final_stage: list[tuple[str, str]]) -> None:
    env = _env(final_stage)
    # The container's own interfaces; only the published port reaches the host.
    assert env.get("HOSTNAME") == "0.0.0.0", (  # noqa: S104
        "runtime stage must set HOSTNAME=0.0.0.0; otherwise server.js binds the "
        "container id and the localhost healthcheck never connects"
    )
    assert env.get("PORT") == "3000"


def test_healthcheck_probes_loopback_on_port_3000(final_stage: list[tuple[str, str]]) -> None:
    checks = [args for kw, args in final_stage if kw == "HEALTHCHECK"]
    assert checks, "runtime stage must define a HEALTHCHECK"
    check = checks[-1]
    assert not check.upper().startswith("NONE"), "HEALTHCHECK must not be disabled"
    assert "CMD" in check.split(), "HEALTHCHECK must run a command"
    assert "process.exit(1)" in check, "HEALTHCHECK probe must be able to report failure"
    urls = re.findall(r"https?://([^/'\"\s]+)", check)
    assert urls, f"HEALTHCHECK has no URL: {check}"
    for hostport in urls:
        assert hostport in {"localhost:3000", "127.0.0.1:3000"}, (
            f"HEALTHCHECK must probe loopback port 3000, got {hostport}"
        )


def test_runtime_runs_as_non_root(final_stage: list[tuple[str, str]]) -> None:
    users = [args.split(":")[0] for kw, args in final_stage if kw == "USER"]
    assert users, "runtime stage must set USER"
    assert users[-1] not in {"root", "0"}, f"runtime stage runs as {users[-1]}"


def test_runtime_strips_npm_npx_and_corepack(final_stage: list[tuple[str, str]]) -> None:
    runs = " ".join(args for kw, args in final_stage if kw == "RUN")
    for path in (
        "/usr/local/lib/node_modules/npm",
        "/usr/local/lib/node_modules/corepack",
        "/usr/local/bin/npm",
        "/usr/local/bin/npx",
        "/usr/local/bin/corepack",
    ):
        assert re.search(r"rm -rf [^&;]*" + re.escape(path) + r"(\s|$)", runs), (
            f"runtime stage no longer removes {path}"
        )
