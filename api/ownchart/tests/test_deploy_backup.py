"""infra/deploy.sh takes a verified pg_dump before `compose up` (ownchart#12).

The api container runs `alembic upgrade head` when it starts, so every
`compose up` is a migration. These tests run the real deploy.sh,
infra/pre-deploy-backup.sh and infra/post-deploy-smoke.sh against shims for
ssh, rsync, curl, sleep and docker. The ssh shim runs the "remote" command locally inside a temp
directory, so the remote half of the deploy is exercised too.

No network, no docker, no real deploy target: the scripts are copied into
a throwaway git repo (committed, so deploy.sh's clean-tree check passes)
so a developer's infra/deploy.env is never sourced.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
DEPLOY_SH = REPO_ROOT / "infra" / "deploy.sh"
BACKUP_SH = REPO_ROOT / "infra" / "pre-deploy-backup.sh"
SMOKE_SH = REPO_ROOT / "infra" / "post-deploy-smoke.sh"

DB_PASSWORD = "pgSENTINELpw0123456789"  # noqa: S105 - test sentinel
ANTHROPIC_KEY = "sk-ant-SENTINELkey0123456789"
SMTP_PASSWORD = "smtpSENTINELpw0123456789"  # noqa: S105 - test sentinel
SECRETS = (DB_PASSWORD, ANTHROPIC_KEY, SMTP_PASSWORD)

BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="deploy.sh needs bash")

# ssh shim: drop options, log argv, run the command locally. stdin is
# passed through, the way real ssh forwards it.
SSH_SHIM = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$SHIM_LOG_DIR/ssh_argv.log"
while [[ $# -gt 0 ]]; do
  case "$1" in
    -o) shift 2 ;;
    -*) shift ;;
    *) break ;;
  esac
done
shift  # user@host
[[ $# -eq 0 ]] && exit 0
exec bash -c "$*"
"""

# rsync shim: copies the source (the staged git-archive tree, or a single
# file) to the "remote" path, without --delete semantics. It records the
# source dir in rsync_sources.log and its file list in rsync_tree.txt
# (rsync_tree_dry.txt for -n). With REAL_RSYNC set it hands the same
# arguments, minus the user@host: prefix, to a real rsync instead.
RSYNC_SHIM = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$SHIM_LOG_DIR/rsync_argv.log"
dry=0
for a in "$@"; do [[ "$a" == -n ]] && dry=1; done
src="${@: -2:1}"
dst="${@: -1}"
dst="${dst#*:}"
if [[ -d "$src" ]]; then
  echo "$src" >> "$SHIM_LOG_DIR/rsync_sources.log"
  suffix=""; [[ $dry == 1 ]] && suffix=_dry
  find "${src%/}" -type f | sed "s|^${src%/}|.|" | LC_ALL=C sort \
    > "$SHIM_LOG_DIR/rsync_tree${suffix}.txt"
fi
if [[ -n "${REAL_RSYNC:-}" ]]; then
  exec "$REAL_RSYNC" "${@:1:$#-1}" "$dst"
fi
[[ $dry == 1 ]] && exit 0
if [[ -d "$src" ]]; then
  mkdir -p "$dst"
  cp -R "${src%/}/." "$dst"
else
  cp "$src" "$dst"
fi
"""

# curl shim for the post-deploy smoke. Healthy by default. Per-URL status
# sequences are comma lists consumed one per call; the last value repeats:
#   FAKE_READYZ_CODES  default 200       ("000" = connection refused)
#   FAKE_READYZ_BODY   body for a 200    (default: all components ok)
#   FAKE_LOGIN_CODES   default 200
READYZ_OK = (
    '{"status":"ok","components":{"db":"ok","migrations":"ok",'
    '"storage":"ok","redis":"ok","worker":"ok"}}'
)
READYZ_DEGRADED = (
    '{"status":"degraded","components":{"db":"ok","migrations":"degraded",'
    '"storage":"ok","redis":"ok","worker":"ok"}}'
)
CURL_SHIM = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$SHIM_LOG_DIR/curl_argv.log"
out=/dev/stdout; fmt=""; url=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    -o|--output) out="$2"; shift 2 ;;
    -w|--write-out) fmt="$2"; shift 2 ;;
    -m|--max-time) shift 2 ;;
    http*) url="$1"; shift ;;
    *) shift ;;
  esac
done
case "$url" in
  */readyz) kind=READYZ ;;
  */login) kind=LOGIN ;;
  *) exit 0 ;;
esac
echo "CURL_${kind} ${url}" >> "$SHIM_LOG_DIR/events.log"
counter="$SHIM_LOG_DIR/curl_${kind}.count"
n=$(( $(cat "$counter" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$counter"
codes_var="FAKE_${kind}_CODES"
IFS=, read -r -a codes <<< "${!codes_var:-200}"
idx=$(( n - 1 ))
(( idx >= ${#codes[@]} )) && idx=$(( ${#codes[@]} - 1 ))
code="${codes[$idx]}"
if [[ "$code" == 000 ]]; then
  [[ -n "$fmt" ]] && printf '000'
  exit 7
fi
# "200stall": headers arrive, then the body times out (curl exit 28).
if [[ "$code" == *stall ]]; then
  code="${code%stall}"
  printf '<html>' > "$out"
  [[ -n "$fmt" ]] && printf '%s' "$code"
  exit 28
fi
if [[ "$kind" == READYZ ]]; then
  # Defaults are assigned apart from ${var:-...}: the JSON's braces would
  # end the expansion early.
  ok_body='__READYZ_OK__'
  degraded_body='__READYZ_DEGRADED__'
  if [[ "$code" == 200 ]]; then
    body="${FAKE_READYZ_BODY-$ok_body}"
  else
    body="${FAKE_READYZ_ERR_BODY-$degraded_body}"
  fi
else
  body="<html>login</html>"
fi
printf '%s' "$body" > "$out"
[[ -n "$fmt" ]] && printf '%s' "$code"
exit 0
""".replace("__READYZ_OK__", READYZ_OK).replace("__READYZ_DEGRADED__", READYZ_DEGRADED)

NOOP_SHIM = "#!/usr/bin/env bash\nexit 0\n"

# docker shim. Behaviour is driven by env vars set per test:
#   FAKE_PG_CID      container id printed by `ps -a -q postgres` ("" = none)
#   FAKE_PG_RUNNING  "1" if `ps --status running` should report it
#   FAKE_DUMP        ok | fail | empty | corrupt | truncated
#   FAKE_ALEMBIC_HEADS / FAKE_ALEMBIC_CURRENT  stdout of `alembic heads` /
#                    `alembic current` (printf %b, so \n splits lines)
#   FAKE_ALEMBIC_FAIL  heads | current: that command exits 1
DOCKER_SHIM = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$SHIM_LOG_DIR/docker_argv.log"
[[ "$1" == compose ]] || exit 99
shift
while [[ $# -gt 0 ]]; do
  case "$1" in
    -f|--env-file|--project-name) shift 2 ;;
    *) break ;;
  esac
done
sub="$1"; shift
case "$sub" in
  ps)
    [[ -n "${FAKE_PS_FAIL:-}" ]] && { echo "Cannot connect to the Docker daemon" >&2; exit 1; }
    if [[ " $* " == *" --status running "* ]]; then
      [[ "${FAKE_PG_RUNNING:-}" == 1 ]] && echo "${FAKE_PG_CID:-}"
    else
      [[ -n "${FAKE_PG_CID:-}" ]] && echo "$FAKE_PG_CID"
    fi
    exit 0
    ;;
  up)
    if [[ " $* " == *" --wait "* && -n "${FAKE_PG_WAIT_FAIL:-}" ]]; then
      echo "postgres did not become healthy" >&2
      exit 1
    fi
    if [[ " $* " == *" postgres"* ]]; then
      echo "PG_ONLY_UP $*" >> "$SHIM_LOG_DIR/events.log"
    else
      echo "COMPOSE_UP $*" >> "$SHIM_LOG_DIR/events.log"
    fi
    exit 0
    ;;
  build)
    echo "COMPOSE_BUILD $*" >> "$SHIM_LOG_DIR/events.log"
    [[ -n "${FAKE_BUILD_FAIL:-}" ]] && { echo "build failed" >&2; exit 1; }
    exit 0
    ;;
  run)
    echo "MIGRATE $*" >> "$SHIM_LOG_DIR/events.log"
    [[ -n "${FAKE_MIGRATE_FAIL:-}" ]] && { echo "alembic: migration failed" >&2; exit 1; }
    exit 0
    ;;
  logs|down)
    echo "COMPOSE_${sub}" >> "$SHIM_LOG_DIR/events.log"
    exit 0
    ;;
  exec)
    [[ "$1" == -T ]] && shift
    shift  # service
    all="$*"
    if [[ "$all" == *pg_isready* ]]; then exit 0; fi
    if [[ "$all" == "alembic heads" || "$all" == "alembic current" ]]; then
      which="${all#alembic }"
      echo "ALEMBIC_${which}" >> "$SHIM_LOG_DIR/events.log"
      echo "INFO  [alembic.runtime.migration] Context impl PostgresqlImpl." >&2
      [[ "${FAKE_ALEMBIC_FAIL:-}" == "$which" ]] && { echo "connection refused" >&2; exit 1; }
      if [[ "$which" == heads ]]; then
        printf '%b\n' "${FAKE_ALEMBIC_HEADS-0057_epic_offline_access_scope (head)}"
      else
        printf '%b\n' "${FAKE_ALEMBIC_CURRENT-0057_epic_offline_access_scope (head)}"
      fi
      exit 0
    fi
    if [[ "$all" == *pg_dump* ]]; then
      echo "PG_DUMP" >> "$SHIM_LOG_DIR/events.log"
      case "${FAKE_DUMP:-ok}" in
        # The shim's pg_restore passes only GOODARCHIVE, so "truncated" tests
        # that the script obeys pg_restore's exit code. That a full
        # `pg_restore --file=/dev/null` catches a cut-off piped dump (and
        # `--list` does not) was checked against a real Postgres 18 cluster.
        ok) printf 'PGDMP\001\016\000GOODARCHIVE'; exit 0 ;;
        truncated) printf 'PGDMP\001\016\000TRUNC'; exit 0 ;;
        fail) echo "pg_dump: error: connection failed" >&2; exit 1 ;;
        empty) exit 0 ;;
        corrupt) printf 'garbage, not an archive'; exit 0 ;;
      esac
    fi
    if [[ "$all" == *pg_restore* ]]; then
      data="$(cat)"
      echo "PG_RESTORE_CHECK" >> "$SHIM_LOG_DIR/events.log"
      [[ "$data" == *GOODARCHIVE* ]] && exit 0
      echo "pg_restore: error: could not read input file: end of file" >&2
      exit 1
    fi
    exit 98
    ;;
esac
exit 97
"""


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


# Files a developer keeps in a real checkout that git ignores; the fixture
# repo ignores the same ones so the clean-tree check passes.
FIXTURE_GITIGNORE = (
    "anthropic_dev_key.txt\n"
    "/Working Docs/\n"
    "/private/\n"
    "infra/deploy.env\n"
    "infra/.env\n"
    "infra/.env.demo\n"
    "infra/config.yaml\n"
)


def git(repo: Path, *args: str) -> str:
    """Run git in the fixture repo, isolated from the developer's git config."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(repo),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Deploy Test",
        "GIT_AUTHOR_EMAIL": "deploy-test@example.invalid",
        "GIT_COMMITTER_NAME": "Deploy Test",
        "GIT_COMMITTER_EMAIL": "deploy-test@example.invalid",
    }
    r = subprocess.run(  # noqa: S603 - fixed git argv in a temp repo
        ["git", "-C", str(repo), *args],  # noqa: S607
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return r.stdout.strip()


class Deploy:
    def __init__(self, tmp_path: Path) -> None:
        self.repo = tmp_path / "repo"
        self.remote = tmp_path / "remote-host"
        self.logs = tmp_path / "logs"
        self.bin = tmp_path / "bin"
        for d in (self.repo / "infra", self.remote / "infra", self.logs, self.bin):
            d.mkdir(parents=True)
        shutil.copy2(DEPLOY_SH, self.repo / "infra" / "deploy.sh")
        shutil.copy2(BACKUP_SH, self.repo / "infra" / "pre-deploy-backup.sh")
        shutil.copy2(SMOKE_SH, self.repo / "infra" / "post-deploy-smoke.sh")
        (self.repo / "anthropic_dev_key.txt").write_text(ANTHROPIC_KEY + "\n")
        (self.repo / ".gitignore").write_text(FIXTURE_GITIGNORE)
        git(self.repo, "init", "-q", "-b", "dev")
        self.commit("fixture")
        (self.remote / "infra" / ".env").write_text(
            "POSTGRES_USER=ownchart\n"
            f"POSTGRES_PASSWORD={DB_PASSWORD}\n"
            "POSTGRES_DB=ownchart\n"
            "OWNCHART_TOKEN_DEK=dek\n"
            "OWNCHART_AUTO_EXPORT_TOKEN=aet\n"
            "ANTHROPIC_API_KEY=old\n"
        )
        _write_exec(self.bin / "ssh", SSH_SHIM)
        _write_exec(self.bin / "rsync", RSYNC_SHIM)
        _write_exec(self.bin / "docker", DOCKER_SHIM)
        _write_exec(self.bin / "curl", CURL_SHIM)
        _write_exec(self.bin / "sleep", NOOP_SHIM)

    def commit(self, message: str) -> str:
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    @property
    def backups(self) -> Path:
        return self.remote / "data" / "backups"

    def existing_db(self, running: bool = True) -> None:
        (self.remote / "data" / "postgres").mkdir(parents=True)
        self.env_extra = {"FAKE_PG_CID": "abc123", "FAKE_PG_RUNNING": "1" if running else ""}

    env_extra: dict[str, str] = {}

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        full_env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(self.repo),
            "OWNCHART_DEPLOY_USER": "deployer",
            "OWNCHART_DEPLOY_HOST": "deploy.invalid",
            "OWNCHART_DEPLOY_DIR": str(self.remote),
            "OWNCHART_SMTP_PASSWORD": SMTP_PASSWORD,
            "SHIM_LOG_DIR": str(self.logs),
            "FAKE_REMOTE_DIR": str(self.remote),
            "FAKE_REPO": str(self.repo),
            **self.env_extra,
            **env,
        }
        assert BASH is not None
        return subprocess.run(  # noqa: S603 - fixed script path, shimmed PATH
            [BASH, str(self.repo / "infra" / "deploy.sh"), *args],
            env=full_env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def events(self) -> list[str]:
        f = self.logs / "events.log"
        return f.read_text().splitlines() if f.exists() else []

    def log(self, name: str) -> str:
        f = self.logs / name
        return f.read_text() if f.exists() else ""

    def compose_up_ran(self) -> bool:
        return any(e.startswith("COMPOSE_UP") for e in self.events())

    def dumps(self) -> list[Path]:
        if not self.backups.exists():
            return []
        return sorted(self.backups.glob("pre-deploy-*.dump"))

    def leftovers(self) -> list[Path]:
        if not self.backups.exists():
            return []
        return [p for p in self.backups.iterdir() if not p.name.startswith("pre-deploy-")]


@pytest.fixture
def deploy(tmp_path: Path) -> Deploy:
    return Deploy(tmp_path)


def test_existing_db_good_dump_then_compose_up(deploy: Deploy) -> None:
    deploy.existing_db()
    r = deploy.run()
    assert r.returncode == 0, r.stderr
    events = deploy.events()
    assert events.index("PG_DUMP") < events.index("PG_RESTORE_CHECK")
    up_at = next(i for i, e in enumerate(events) if e.startswith("COMPOSE_UP"))
    assert up_at > events.index("PG_RESTORE_CHECK")
    assert events[0].startswith("COMPOSE_BUILD")
    dumps = deploy.dumps()
    assert len(dumps) == 1
    assert dumps[0].read_bytes().startswith(b"PGDMP")
    assert stat.S_IMODE(dumps[0].stat().st_mode) == 0o600
    assert deploy.leftovers() == []
    assert "pre-deploy backup verified" in r.stdout


def test_no_build_also_backs_up_before_up(deploy: Deploy) -> None:
    deploy.existing_db()
    r = deploy.run("--no-build")
    assert r.returncode == 0, r.stderr
    events = deploy.events()
    up = [e for e in events if e.startswith("COMPOSE_UP")]
    assert up
    assert not any(e.startswith("COMPOSE_BUILD") for e in events)
    assert events.index("PG_DUMP") < events.index(up[0])
    assert len(deploy.dumps()) == 1


@pytest.mark.parametrize("flag", ["--logs", "--down"])
def test_logs_and_down_skip_backup(deploy: Deploy, flag: str) -> None:
    deploy.existing_db()
    r = deploy.run(flag)
    assert r.returncode == 0, r.stderr
    assert deploy.events() == [f"COMPOSE_{flag.lstrip('-')}"]
    assert deploy.dumps() == []


def test_pg_dump_failure_aborts_before_up(deploy: Deploy) -> None:
    deploy.existing_db()
    r = deploy.run(FAKE_DUMP="fail")
    assert r.returncode != 0
    assert not deploy.compose_up_ran()
    assert "pg_dump failed" in r.stderr
    assert "Deploy aborted" in r.stderr
    assert deploy.dumps() == []
    assert deploy.leftovers() == []


@pytest.mark.parametrize("mode", ["empty", "corrupt", "truncated"])
def test_bad_dump_fails_verification_and_is_removed(deploy: Deploy, mode: str) -> None:
    deploy.existing_db()
    r = deploy.run(FAKE_DUMP=mode)
    assert r.returncode != 0
    assert not deploy.compose_up_ran()
    assert deploy.dumps() == []
    assert deploy.leftovers() == []


def test_first_deploy_without_db_proceeds(deploy: Deploy) -> None:
    r = deploy.run()
    assert r.returncode == 0, r.stderr
    assert "first deploy, nothing to back up" in r.stdout
    assert "PG_DUMP" not in deploy.events()
    assert deploy.compose_up_ran()


def test_data_dir_without_container_is_not_first_deploy(deploy: Deploy) -> None:
    # After `--down` the containers are gone but data/postgres remains.
    deploy.existing_db()
    deploy.env_extra = {"FAKE_PG_CID": "", "FAKE_PG_RUNNING": ""}
    r = deploy.run()
    assert r.returncode == 0, r.stderr
    events = deploy.events()
    pg_up = next(i for i, e in enumerate(events) if e.startswith("PG_ONLY_UP"))
    assert "--no-deps" in events[pg_up] and "--no-recreate" in events[pg_up]
    assert pg_up < events.index("PG_DUMP")
    assert len(deploy.dumps()) == 1


def test_stopped_container_is_started_alone(deploy: Deploy) -> None:
    deploy.existing_db(running=False)
    r = deploy.run()
    assert r.returncode == 0, r.stderr
    events = deploy.events()
    assert [e for e in events if not e.startswith("COMPOSE_BUILD")][0].startswith("PG_ONLY_UP")
    assert events.index("PG_DUMP") < next(
        i for i, e in enumerate(events) if e.startswith("COMPOSE_UP")
    )


def test_retention_keeps_newest_and_the_new_dump(deploy: Deploy) -> None:
    deploy.existing_db()
    deploy.backups.mkdir(parents=True)
    old = [deploy.backups / f"pre-deploy-2026010{i}T000000Z.dump" for i in range(1, 6)]
    for p in old:
        p.write_bytes(b"PGDMP old")
    # A future-dated file (clock skew) must not push out the new dump.
    future = deploy.backups / "pre-deploy-29990101T000000Z.dump"
    future.write_bytes(b"PGDMP future")
    unrelated = deploy.backups / "manual-export.dump"
    unrelated.write_bytes(b"keep me")

    r = deploy.run(OWNCHART_BACKUP_KEEP="3")
    assert r.returncode == 0, r.stderr
    names = {p.name for p in deploy.dumps()}
    new = [n for n in names if not n.startswith(("pre-deploy-2026010", "pre-deploy-2999"))]
    assert len(new) == 1
    assert len(names) == 3
    assert future.name in names
    assert unrelated.exists()


@pytest.mark.parametrize("keep", ["0", "-1", "abc", "1; touch pwned"])
def test_bad_keep_value_rejected_before_anything_runs(deploy: Deploy, keep: str) -> None:
    deploy.existing_db()
    r = deploy.run(OWNCHART_BACKUP_KEEP=keep)
    assert r.returncode != 0
    assert deploy.log("ssh_argv.log") == ""
    assert deploy.events() == []


def test_secrets_never_in_output_or_ssh_argv(deploy: Deploy) -> None:
    deploy.existing_db()
    r = deploy.run()
    assert r.returncode == 0, r.stderr
    argv = deploy.log("ssh_argv.log") + deploy.log("docker_argv.log") + deploy.log("rsync_argv.log")
    assert argv
    for secret in SECRETS:
        assert secret not in r.stdout
        assert secret not in r.stderr
        assert secret not in argv
    # The secrets that the deploy refreshes still reach the remote .env.
    env = (deploy.remote / "infra" / ".env").read_text()
    assert f"ANTHROPIC_API_KEY={ANTHROPIC_KEY}" in env
    assert f"OWNCHART_SMTP_PASSWORD={SMTP_PASSWORD}" in env
    assert f"POSTGRES_PASSWORD={DB_PASSWORD}" in env
    assert env.count("ANTHROPIC_API_KEY=") == 1
    assert stat.S_IMODE((deploy.remote / "infra" / ".env").stat().st_mode) == 0o600


def test_secrets_safe_on_failed_backup(deploy: Deploy) -> None:
    deploy.existing_db()
    r = deploy.run(FAKE_DUMP="fail")
    assert r.returncode != 0
    argv = deploy.log("ssh_argv.log") + deploy.log("docker_argv.log")
    for secret in SECRETS:
        assert secret not in r.stdout + r.stderr + argv


def test_env_upsert_does_not_truncate_unreadable_env(deploy: Deploy) -> None:
    deploy.existing_db()
    env_file = deploy.remote / "infra" / ".env"
    original = env_file.read_text()
    env_file.chmod(0o000)
    try:
        if os.access(env_file, os.R_OK):
            pytest.skip("running as root; cannot make .env unreadable")
        r = deploy.run()
    finally:
        env_file.chmod(0o600)
    assert r.returncode != 0
    assert env_file.read_text() == original
    assert not deploy.compose_up_ran()


def test_deploy_dir_with_space_rejected(deploy: Deploy, tmp_path: Path) -> None:
    r = deploy.run(OWNCHART_DEPLOY_DIR=str(tmp_path / "has space"))
    assert r.returncode != 0
    assert "without spaces" in r.stderr
    assert deploy.log("ssh_argv.log") == ""


def test_docker_query_failure_aborts(deploy: Deploy) -> None:
    deploy.existing_db()
    r = deploy.run(FAKE_PS_FAIL="1")
    assert r.returncode != 0
    assert "could not query docker compose" in r.stderr
    ev = deploy.events()
    assert "PG_DUMP" not in ev
    assert not any(e.startswith("MIGRATE") for e in ev)
    assert not deploy.compose_up_ran()


def test_low_disk_space_aborts_before_dump(deploy: Deploy) -> None:
    deploy.existing_db()
    deploy.backups.mkdir(parents=True)
    (deploy.backups / "pre-deploy-20260101T000000Z.dump").write_bytes(b"PGDMP" + b"x" * 400_000)
    _write_exec(
        deploy.bin / "df",
        "#!/usr/bin/env bash\necho 'Filesystem 1024-blocks Used Available Capacity Mounted'\n"
        "echo 'fake 1000 900 100 90% /'\n",
    )
    r = deploy.run()
    assert r.returncode != 0
    assert "KB free" in r.stderr
    assert "PG_DUMP" not in deploy.events()
    assert not deploy.compose_up_ran()


def _generated_values(env_text: str, keys: tuple[str, ...]) -> list[str]:
    out = []
    for line in env_text.splitlines():
        k, _, v = line.partition("=")
        if k in keys and v:
            out.append(v)
    return out


def test_backfilled_secrets_not_in_ssh_argv(deploy: Deploy) -> None:
    deploy.existing_db()
    env_file = deploy.remote / "infra" / ".env"
    env_file.write_text(
        "POSTGRES_USER=ownchart\n"
        f"POSTGRES_PASSWORD={DB_PASSWORD}\n"
        "POSTGRES_DB=ownchart\n"
        "ANTHROPIC_API_KEY=old\n"
    )
    r = deploy.run()
    assert r.returncode == 0, r.stderr
    keys = ("OWNCHART_TOKEN_DEK", "OWNCHART_AUTO_EXPORT_TOKEN")
    generated = _generated_values(env_file.read_text(), keys)
    assert len(generated) == 2
    argv = deploy.log("ssh_argv.log")
    for value in generated:
        assert value not in argv
        assert value not in r.stdout + r.stderr


def test_fresh_env_secrets_not_in_ssh_argv(deploy: Deploy) -> None:
    env_file = deploy.remote / "infra" / ".env"
    env_file.unlink()
    r = deploy.run()
    assert r.returncode == 0, r.stderr
    keys = (
        "POSTGRES_PASSWORD",
        "SESSION_SECRET",
        "OWNCHART_TOKEN_DEK",
        "OWNCHART_AUTO_EXPORT_TOKEN",
        "ANTHROPIC_API_KEY",
        "OWNCHART_SMTP_PASSWORD",
    )
    generated = _generated_values(env_file.read_text(), keys)
    assert len(generated) == len(keys)
    argv = deploy.log("ssh_argv.log")
    for value in generated:
        assert value not in argv
        assert value not in r.stdout + r.stderr
    assert "first deploy, nothing to back up" in r.stdout


# ---------------------------------------------------------------------------
# Age-based retention and encryption at rest (ownchart#128)

AGE_RECIPIENT = "age1" + "q" * 58

# age shim: `age -r|-R <recipient> -o <out> <in>`. Writes the real age
# header, the recipient and the plaintext length, never the plaintext.
AGE_SHIM = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$SHIM_LOG_DIR/age_argv.log"
[[ -n "${FAKE_AGE_FAIL:-}" ]] && { echo "age: error" >&2; exit 1; }
out=""; rec=""
while [[ $# -gt 1 ]]; do
  case "$1" in
    -r|-R) rec="$2"; shift 2 ;;
    -o) out="$2"; shift 2 ;;
    *) break ;;
  esac
done
in="$1"
printf 'age-encryption.org/v1\n-> %s %s\n' "$rec" "$(wc -c < "$in" | tr -d ' ')" > "$out"
"""


def _set_mtime_days_ago(p: Path, days: float) -> None:
    import time

    t = time.time() - days * 86400
    os.utime(p, (t, t))


def test_age_pruning_deletes_old_dumps_but_never_the_new_one(deploy: Deploy) -> None:
    deploy.existing_db()
    deploy.backups.mkdir(parents=True)
    old = deploy.backups / "pre-deploy-20260101T000000Z.dump"
    old.write_bytes(b"PGDMP old")
    _set_mtime_days_ago(old, 45)
    old_enc = deploy.backups / "pre-deploy-20260102T000000Z.dump.age"
    old_enc.write_bytes(b"age-encryption.org/v1 old")
    _set_mtime_days_ago(old_enc, 31)
    recent = deploy.backups / "pre-deploy-20260103T000000Z.dump"
    recent.write_bytes(b"PGDMP recent")
    _set_mtime_days_ago(recent, 5)
    unrelated = deploy.backups / "manual-export.dump"
    unrelated.write_bytes(b"keep me")
    _set_mtime_days_ago(unrelated, 400)

    r = deploy.run()
    assert r.returncode == 0, r.stderr
    names = {p.name for p in deploy.backups.iterdir()}
    assert old.name not in names
    assert old_enc.name not in names
    assert recent.name in names
    assert unrelated.name in names
    assert len(deploy.dumps()) == 2  # recent + the new one
    assert "older than 30 days" in r.stdout


def test_max_age_from_env_file_and_zero_turns_it_off(deploy: Deploy) -> None:
    deploy.existing_db()
    deploy.backups.mkdir(parents=True)
    old = deploy.backups / "pre-deploy-20260101T000000Z.dump"
    old.write_bytes(b"PGDMP old")
    _set_mtime_days_ago(old, 400)
    env_file = deploy.remote / "infra" / ".env"
    env_file.write_text(env_file.read_text() + "OWNCHART_BACKUP_MAX_AGE_DAYS=0\n")
    r = deploy.run()
    assert r.returncode == 0, r.stderr
    assert old.exists()
    # Two runs can land in the same second; clear the first run's dump so
    # the second does not refuse on a name clash.
    for p in deploy.dumps():
        if p != old:
            p.unlink()

    r = deploy.run(OWNCHART_BACKUP_MAX_AGE_DAYS="7")
    assert r.returncode == 0, r.stderr
    assert not old.exists()


@pytest.mark.parametrize("value", ["-1", "abc", "07", "1; touch pwned"])
def test_bad_max_age_rejected_before_dump(deploy: Deploy, value: str) -> None:
    deploy.existing_db()
    r = deploy.run(OWNCHART_BACKUP_MAX_AGE_DAYS=value)
    assert r.returncode != 0
    assert "OWNCHART_BACKUP_MAX_AGE_DAYS" in r.stderr
    assert "PG_DUMP" not in deploy.events()
    assert not deploy.compose_up_ran()
    assert not (deploy.remote / "pwned").exists()


def test_age_recipient_writes_only_an_encrypted_dump(deploy: Deploy) -> None:
    deploy.existing_db()
    _write_exec(deploy.bin / "age", AGE_SHIM)
    r = deploy.run(OWNCHART_BACKUP_AGE_RECIPIENT=AGE_RECIPIENT)
    assert r.returncode == 0, r.stderr
    files = sorted(p.name for p in deploy.backups.iterdir())
    assert len(files) == 1, files
    assert files[0].startswith("pre-deploy-") and files[0].endswith(".dump.age")
    data = (deploy.backups / files[0]).read_bytes()
    assert data.startswith(b"age-encryption.org/v1")
    assert b"GOODARCHIVE" not in data
    assert stat.S_IMODE((deploy.backups / files[0]).stat().st_mode) == 0o600
    # Verification ran on the plaintext before encryption.
    events = deploy.events()
    assert events.index("PG_RESTORE_CHECK") < next(
        i for i, e in enumerate(events) if e.startswith("COMPOSE_UP")
    )
    assert f"-r {AGE_RECIPIENT}" in deploy.log("age_argv.log")


def test_age_recipient_read_from_env_file(deploy: Deploy) -> None:
    deploy.existing_db()
    _write_exec(deploy.bin / "age", AGE_SHIM)
    env_file = deploy.remote / "infra" / ".env"
    env_file.write_text(
        env_file.read_text() + f'OWNCHART_BACKUP_AGE_RECIPIENT="{AGE_RECIPIENT}"\n'
    )
    r = deploy.run()
    assert r.returncode == 0, r.stderr
    assert [p.suffix for p in deploy.backups.iterdir()] == [".age"]


def test_age_failure_aborts_and_leaves_no_plaintext(deploy: Deploy) -> None:
    deploy.existing_db()
    _write_exec(deploy.bin / "age", AGE_SHIM)
    r = deploy.run(OWNCHART_BACKUP_AGE_RECIPIENT=AGE_RECIPIENT, FAKE_AGE_FAIL="1")
    assert r.returncode != 0
    assert "age encryption failed" in r.stderr
    assert not deploy.compose_up_ran()
    assert list(deploy.backups.iterdir()) == []


@pytest.mark.parametrize("value", ["not-a-key", "age1short", "relative/recipients.txt"])
def test_bad_age_recipient_rejected_before_dump(deploy: Deploy, value: str) -> None:
    deploy.existing_db()
    _write_exec(deploy.bin / "age", AGE_SHIM)
    r = deploy.run(OWNCHART_BACKUP_AGE_RECIPIENT=value)
    assert r.returncode != 0
    assert "OWNCHART_BACKUP_AGE_RECIPIENT" in r.stderr
    assert "PG_DUMP" not in deploy.events()


@pytest.mark.skipif(shutil.which("age") is not None, reason="a real age binary is installed")
def test_missing_age_binary_rejected_before_dump(deploy: Deploy) -> None:
    deploy.existing_db()
    r = deploy.run(OWNCHART_BACKUP_AGE_RECIPIENT=AGE_RECIPIENT)
    assert r.returncode != 0
    assert "age binary is not installed" in r.stderr
    assert "PG_DUMP" not in deploy.events()


def test_encryption_needs_more_free_space_than_a_plain_dump(deploy: Deploy) -> None:
    # 400 KB last dump, 800 KB free: enough for 1.5x, not for 2.5x.
    deploy.existing_db()
    deploy.backups.mkdir(parents=True)
    (deploy.backups / "pre-deploy-20260101T000000Z.dump").write_bytes(b"PGDMP" + b"x" * 400_000)
    _write_exec(
        deploy.bin / "df",
        "#!/usr/bin/env bash\necho 'Filesystem 1024-blocks Used Available Capacity Mounted'\n"
        "echo 'fake 9000 8200 800 90% /'\n",
    )
    _write_exec(deploy.bin / "age", AGE_SHIM)
    r = deploy.run(OWNCHART_BACKUP_AGE_RECIPIENT=AGE_RECIPIENT)
    assert r.returncode != 0
    assert "2.5x the last dump" in r.stderr
    assert "PG_DUMP" not in deploy.events()

    r = deploy.run()
    assert r.returncode == 0, r.stderr
    assert "PG_DUMP" in deploy.events()
