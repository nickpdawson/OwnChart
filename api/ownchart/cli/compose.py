"""Docker Compose plumbing shared by the operator commands.

Rules every caller relies on:

- Commands run as argument lists through ``subprocess.run``; no shell on
  the host, so nothing an operator types is ever parsed by ``sh``.
- No secret goes on a command line. Postgres commands run inside the
  postgres container over its local socket as ``$POSTGRES_USER``; the
  ``sh -c`` scripts below are fixed strings whose variables expand inside
  the container (the same approach as ``infra/pre-deploy-backup.sh``).
- Subprocess stderr is only shown after ``Redactor`` has removed every
  value found in the env file.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Protocol, TextIO

# The pg_dump custom-format header.
PGDUMP_MAGIC = b"PGDMP"

# Alembic revision ids are hex in this repo; allow the general identifier
# shape so a hand-named revision still parses.
REV_RE = re.compile(r"^[A-Za-z0-9_]+$")
_STATE_RE = re.compile(r"^[a-z0-9_]+$")
SECRET_KEY_RE = re.compile(r"(^|_)(PASSWORD|SECRET|KEY|TOKEN|DEK)$", re.IGNORECASE)


@dataclass(frozen=True)
class CmdResult:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def text(self) -> str:
        return self.stdout.decode("utf-8", errors="replace")


class Runner(Protocol):
    def __call__(
        self,
        argv: Sequence[str],
        *,
        stdin: BinaryIO | bytes | None = None,
        stdout: BinaryIO | None = None,
        timeout: float | None = None,
    ) -> CmdResult: ...


def subprocess_runner(
    argv: Sequence[str],
    *,
    stdin: BinaryIO | bytes | None = None,
    stdout: BinaryIO | None = None,
    timeout: float | None = None,
) -> CmdResult:
    """Run ``argv`` without a shell.

    ``stdout`` given: the child writes straight into that file (dumps are
    never held in memory). Otherwise stdout is captured. Missing binary →
    127, timeout → 124, like a shell would report them.
    """
    args = [str(a) for a in argv]
    input_bytes = stdin if isinstance(stdin, bytes) else None
    stdin_file = None if isinstance(stdin, bytes) else stdin
    try:
        proc = subprocess.run(  # noqa: S603 - argv list, never a shell
            args,
            input=input_bytes,
            stdin=stdin_file if input_bytes is None else None,
            stdout=stdout if stdout is not None else subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return CmdResult(127, b"", f"{args[0]}: not found".encode())
    except subprocess.TimeoutExpired:
        return CmdResult(124, b"", f"{args[0]}: timed out after {timeout}s".encode())
    out = proc.stdout if isinstance(proc.stdout, bytes) else b""
    return CmdResult(proc.returncode, out, proc.stderr or b"")


# ---------------------------------------------------------------------------
# Env file: key names for checks, values only for redaction.


_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def parse_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE pairs from a compose env file. Values are kept in memory
    for redaction and emptiness checks only; callers never print them."""
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _ENV_LINE.match(line)
        if not m:
            continue
        key, value = m.group(1), m.group(2).strip()
        if value[:1] in ("'", '"'):
            # Up to the LAST matching quote, so an escaped quote inside the
            # value cannot cut it short and leave the rest unredacted.
            end = value.rfind(value[0])
            value = value[1:end] if end > 0 else value[1:]
        else:
            # Compose drops " # comment" after an unquoted value.
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        values[key] = value
    return values


@dataclass
class Redactor:
    secrets: list[str] = field(default_factory=list)

    @classmethod
    def from_env_file(cls, path: Path) -> Redactor:
        try:
            values = parse_env_file(path)
        except OSError:
            return cls()
        # Values of secret-named keys are redacted whatever their length.
        # Other short values ("prod", "false", "1") are config, and replacing
        # them would mangle ordinary words in error text.
        secrets = {
            v
            for k, v in values.items()
            if v and (len(v) >= 6 or SECRET_KEY_RE.search(k))
        }
        return cls(sorted(secrets, key=len, reverse=True))

    def __call__(self, text: str) -> str:
        for s in self.secrets:
            text = text.replace(s, "[redacted]")
        return text

    def stderr_line(self, result: CmdResult, limit: int = 300) -> str:
        """Last non-empty stderr line, redacted and truncated."""
        lines = [
            ln.strip()
            for ln in result.stderr.decode("utf-8", errors="replace").splitlines()
            if ln.strip()
        ]
        if not lines:
            return f"exit {result.returncode}"
        return self(lines[-1])[:limit]


# ---------------------------------------------------------------------------
# Compose wrapper.


# Fixed scripts run by `sh` INSIDE the postgres container. They contain no
# operator input; $POSTGRES_USER / $POSTGRES_DB come from the container env.
PG_ISREADY = 'exec pg_isready -q -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
PG_DUMP = 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom'
PSQL = 'exec psql -X -q -v ON_ERROR_STOP=1 -tA -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
# Drop and recreate the application database. --force ends leftover
# sessions; the maintenance database `postgres` exists in the official image.
PG_RECREATE_DB = (
    'dropdb --if-exists --force -U "$POSTGRES_USER" "$POSTGRES_DB" '
    '&& exec createdb -U "$POSTGRES_USER" -O "$POSTGRES_USER" "$POSTGRES_DB"'
)
PG_RESTORE = (
    'exec pg_restore --exit-on-error --single-transaction --no-owner '
    '-U "$POSTGRES_USER" -d "$POSTGRES_DB"'
)

ALEMBIC_TABLE_EXISTS_SQL = b"SELECT to_regclass('public.alembic_version') IS NOT NULL;\n"
ALEMBIC_CURRENT_SQL = b"SELECT version_num FROM alembic_version;\n"


class ComposeError(RuntimeError):
    """A compose step failed. The message is already redacted."""


@dataclass
class Compose:
    compose_file: Path
    env_file: Path
    runner: Runner
    redact: Redactor

    def argv(self, *args: str) -> list[str]:
        return [
            "docker",
            "compose",
            "-f",
            str(self.compose_file),
            "--env-file",
            str(self.env_file),
            *args,
        ]

    def run(
        self,
        *args: str,
        stdin: BinaryIO | bytes | None = None,
        stdout: BinaryIO | None = None,
        timeout: float | None = 600,
    ) -> CmdResult:
        return self.runner(self.argv(*args), stdin=stdin, stdout=stdout, timeout=timeout)

    def check(self, what: str, *args: str, timeout: float | None = 600) -> CmdResult:
        result = self.run(*args, timeout=timeout)
        if not result.ok:
            raise ComposeError(f"{what} failed: {self.redact.stderr_line(result)}")
        return result

    def pg_sh(
        self,
        script: str,
        *,
        stdin: BinaryIO | bytes | None = None,
        stdout: BinaryIO | None = None,
        timeout: float | None = 600,
    ) -> CmdResult:
        return self.run(
            "exec", "-T", "postgres", "sh", "-c", script,
            stdin=stdin, stdout=stdout, timeout=timeout,
        )

    # -- service state ---------------------------------------------------

    def running(self, service: str) -> bool:
        result = self.run("ps", "-q", "--status", "running", service, timeout=60)
        if not result.ok:
            raise ComposeError(
                f"docker compose ps {service} failed: {self.redact.stderr_line(result)}"
            )
        return bool(result.text().strip())

    def ensure_postgres(
        self,
        *,
        sleep: Callable[[float], None] = time.sleep,
        tries: int = 60,
        interval: float = 2.0,
        recreate: bool = False,
    ) -> None:
        """Start postgres alone if needed and wait until it accepts
        connections. ``--no-deps`` leaves api/worker/migrate alone."""
        if recreate or not self.running("postgres"):
            args = ["up", "-d", "--no-deps", "--no-build"]
            if not recreate:
                args.append("--no-recreate")
            self.check("starting postgres", *args, "postgres")
        for attempt in range(tries):
            if self.pg_sh(PG_ISREADY, timeout=30).ok:
                return
            if attempt + 1 < tries:
                sleep(interval)
        raise ComposeError("postgres did not become ready")

    # -- alembic ---------------------------------------------------------

    def db_alembic_rev(self) -> str | None:
        """The revision stamped in the live database, or None when the
        database has never been migrated. Needs only postgres running."""
        exists = self.pg_sh(PSQL, stdin=ALEMBIC_TABLE_EXISTS_SQL, timeout=60)
        if not exists.ok:
            raise ComposeError(f"reading alembic_version failed: {self.redact.stderr_line(exists)}")
        if exists.text().strip() != "t":
            return None
        current = self.pg_sh(PSQL, stdin=ALEMBIC_CURRENT_SQL, timeout=60)
        if not current.ok:
            raise ComposeError(
                f"reading alembic_version failed: {self.redact.stderr_line(current)}"
            )
        revs = [ln.strip() for ln in current.text().splitlines() if ln.strip()]
        if len(revs) != 1 or not REV_RE.match(revs[0]):
            raise ComposeError(f"alembic_version holds {len(revs)} usable row(s), expected 1")
        return revs[0]

    def image_alembic_head(self) -> str:
        """The single migration head baked into the running api image."""
        result = self.run("exec", "-T", "api", "alembic", "heads", timeout=120)
        if not result.ok:
            raise ComposeError(f"alembic heads failed: {self.redact.stderr_line(result)}")
        return parse_alembic_heads(result.text())


def parse_alembic_heads(output: str) -> str:
    heads = []
    for line in output.splitlines():
        if "(head)" not in line:
            continue
        token = line.split()[0]
        if REV_RE.match(token):
            heads.append(token)
    if len(heads) != 1:
        raise ComposeError(f"expected exactly one alembic head, found {len(heads)}")
    return heads[0]


def parse_compose_ps(output: str) -> dict[str, dict[str, str]]:
    """Service → {"state", "health"} from ``docker compose ps --format json``.

    Compose ≥2.21 prints one object per line; older releases print one
    array. Only the state words are kept.
    """
    text = output.strip()
    if not text:
        return {}
    items: list[object]
    if text.startswith("["):
        loaded = json.loads(text)
        items = loaded if isinstance(loaded, list) else []
    else:
        items = [json.loads(line) for line in text.splitlines() if line.strip()]
    services: dict[str, dict[str, str]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Service", ""))
        if not name:
            continue
        services[name] = {
            "state": str(item.get("State", "")).lower(),
            "health": str(item.get("Health", "")).lower(),
        }
    return services


# ---------------------------------------------------------------------------
# /readyz probe.


@dataclass(frozen=True)
class Readyz:
    http_status: int
    status: str
    components: dict[str, str]

    @property
    def ok(self) -> bool:
        return self.http_status == 200 and self.status == "ok"

    def summary(self) -> str:
        if self.http_status == 0:
            return "no response"
        if not self.status:
            return f"HTTP {self.http_status}, body is not the /readyz JSON"
        parts = ", ".join(f"{k}={v}" for k, v in sorted(self.components.items()))
        return f"HTTP {self.http_status} status={self.status}" + (f" ({parts})" if parts else "")


HttpGet = Callable[[str, float], tuple[int, bytes]]


def urllib_get(url: str, timeout: float) -> tuple[int, bytes]:
    """GET a loopback URL. (0, b"") when nothing answered."""
    if not url.startswith("http://127.0.0.1:"):
        raise ValueError("readyz probes go to http://127.0.0.1 only")
    # No ProxyHandler entries: an http_proxy in the environment must not
    # route the loopback probe through a proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            return int(resp.status), resp.read(65536)
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read(65536)
    except (urllib.error.URLError, OSError, TimeoutError):
        return 0, b""


def parse_readyz(http_status: int, body: bytes) -> Readyz:
    """Keep only the state words from the body; anything else (a proxy
    error page, a traceback) is dropped, never echoed."""
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return Readyz(http_status, "", {})
    if not isinstance(data, dict):
        return Readyz(http_status, "", {})
    status = data.get("status")
    status = status if isinstance(status, str) and _STATE_RE.match(status) else ""
    comps_raw = data.get("components")
    comps: dict[str, str] = {}
    if isinstance(comps_raw, dict):
        for k, v in comps_raw.items():
            if (
                isinstance(k, str)
                and isinstance(v, str)
                and _STATE_RE.match(k)
                and _STATE_RE.match(v)
            ):
                comps[k] = v
    return Readyz(http_status, status, comps)


def probe_readyz(http_get: HttpGet, port: int, timeout: float = 5.0) -> Readyz:
    code, body = http_get(f"http://127.0.0.1:{port}/readyz", timeout)
    return parse_readyz(code, body)


def wait_readyz(
    http_get: HttpGet,
    port: int,
    *,
    attempts: int,
    interval: float,
    sleep: Callable[[float], None],
) -> Readyz:
    last = Readyz(0, "", {})
    for attempt in range(attempts):
        last = probe_readyz(http_get, port)
        if last.ok:
            return last
        if attempt + 1 < attempts:
            sleep(interval)
    return last


def say(out: TextIO, message: str) -> None:
    out.write(message + "\n")
    out.flush()


@dataclass
class Context:
    """Everything a command touches outside the process, injectable."""

    compose: Compose
    data_dir: Path
    api_port: int
    out: TextIO
    err: TextIO
    http_get: HttpGet = urllib_get
    sleep: Callable[[float], None] = time.sleep
    readyz_attempts: int = 30
    readyz_interval: float = 2.0
    pg_wait_tries: int = 60

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"

    def info(self, message: str) -> None:
        say(self.out, message)

    def error(self, message: str) -> None:
        say(self.err, message)
