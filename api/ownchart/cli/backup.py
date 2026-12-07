"""``ownchart backup``: a verified, checksummed database backup.

Layout of one backup (directory 0700, files 0600)::

    <output-dir>/ownchart-backup-<UTC stamp>-<label>/
        ownchart-<UTC stamp>.dump    pg_dump custom format
        data-<UTC stamp>.tar.gz      only with --include-data
        manifest.json                version, alembic rev, sha256 per file

Everything is written into a hidden staging directory next to the final
one and renamed into place only after the dump has been read back in
full. Any failure removes the staging directory, so a backup directory
that exists is a complete one.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tarfile
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ownchart.cli.compose import PG_DUMP, PGDUMP_MAGIC, ComposeError, Context
from ownchart.version import VERSION

MANIFEST_NAME = "manifest.json"
MANIFEST_FORMAT = "ownchart-backup"
MANIFEST_FORMAT_VERSION = 1
BACKUP_PREFIX = "ownchart-backup-"
STAGING_PREFIX = ".ownchart-backup-"

# Never copied into the data tarball: the live database files (the dump
# covers them, and copying a running cluster gives a corrupt copy) and the
# backups themselves.
_DATA_EXCLUDES = ("postgres", "backups")
_LABEL_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


class BackupError(RuntimeError):
    """The backup did not complete. Partial files are already removed."""


@dataclass(frozen=True)
class BackupResult:
    path: Path
    dump: Path
    alembic_rev: str | None
    files: dict[str, str]  # name -> sha256


def utc_stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def open_private(path: Path) -> int:
    """Create ``path`` exclusively with mode 0600 regardless of umask."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.fchmod(fd, 0o600)
    return fd


def ensure_private_dir(path: Path) -> None:
    """Create ``path`` (and parents) with the leaf 0700.

    An existing directory keeps its mode (``--output-dir /tmp`` must not
    lock other users out); each backup lives in its own 0700 directory
    inside it anyway. A world-writable one without the sticky bit is
    refused: anyone could swap the finished backup.
    """
    if path.exists():
        if not path.is_dir():
            raise BackupError(f"{path} is not a directory")
        mode = path.stat().st_mode
        if mode & (stat.S_IWOTH | stat.S_IWGRP) and not mode & stat.S_ISVTX:
            who = "world" if mode & stat.S_IWOTH else "group"
            raise BackupError(f"{path} is {who}-writable; choose a private directory")
        return
    path.mkdir(parents=True)
    os.chmod(path, 0o700)


def newest_dump_size(directory: Path) -> int:
    """Size of the newest earlier dump in ``directory`` (either naming
    scheme), used to estimate the space a new dump needs."""
    candidates = list(directory.glob("pre-deploy-*.dump"))
    candidates += list(directory.glob(f"{BACKUP_PREFIX}*/*.dump"))
    if not candidates:
        return 0
    newest = max(candidates, key=lambda p: p.stat().st_mtime)
    return newest.stat().st_size


def verify_dump(ctx: Context, dump: Path) -> int:
    """Read the dump back through the postgres container's pg_restore.

    ``--list`` proves the table of contents parses and is non-empty. A dump
    streamed through a pipe has no data offsets, so ``--list`` alone would
    pass a truncated file: the second pass renders the whole archive to
    /dev/null, reading every data block without touching a database.
    Returns the number of TOC entries.
    """
    with dump.open("rb") as fh:
        if fh.read(len(PGDUMP_MAGIC)) != PGDUMP_MAGIC:
            raise BackupError("dump does not start with the pg_dump custom-format header")
    with dump.open("rb") as fh:
        listed = ctx.compose.run(
            "exec", "-T", "postgres", "pg_restore", "--list", stdin=fh, timeout=None
        )
    if not listed.ok:
        raise BackupError(
            f"pg_restore --list rejected the dump: {ctx.compose.redact.stderr_line(listed)}"
        )
    entries = [
        ln for ln in listed.text().splitlines() if ln.strip() and not ln.lstrip().startswith(";")
    ]
    if not entries:
        raise BackupError("pg_restore --list found no entries in the dump")
    with dump.open("rb") as fh:
        full = ctx.compose.run(
            "exec", "-T", "postgres", "pg_restore", "--file=/dev/null", stdin=fh, timeout=None
        )
    if not full.ok:
        raise BackupError(
            f"pg_restore could not read the whole dump: {ctx.compose.redact.stderr_line(full)}"
        )
    return len(entries)


def _tar_data(data_dir: Path, target: Path, skip: Path) -> None:
    """gzip tarball of ``data_dir`` as ``data/...``, without the live
    database, earlier backups, or the backup being written (``skip``)."""
    skip_abs = skip.absolute()

    def keep(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        rel = Path(info.name).relative_to("data")
        if rel.parts and rel.parts[0] in _DATA_EXCLUDES:
            return None
        # tarfile does not descend into a directory the filter drops.
        if (data_dir / rel).absolute().is_relative_to(skip_abs):
            return None
        return info

    fd = open_private(target)
    with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
        tar.add(data_dir, arcname="data", filter=keep)


def write_manifest(path: Path, manifest: dict[str, object]) -> None:
    fd = open_private(path)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())


def run_backup(
    ctx: Context,
    *,
    output_dir: Path | None = None,
    include_data: bool = False,
    dry_run: bool = False,
    label: str = "manual",
    now: datetime | None = None,
) -> BackupResult | None:
    """Make one backup. Returns None on a dry run, raises BackupError on
    any failure after removing everything it wrote."""
    out_dir = output_dir or ctx.backup_dir
    stamp = utc_stamp(now)
    if not _LABEL_RE.match(label):
        raise BackupError(f"invalid backup label {label!r}")
    # The label is part of the name so a safety backup taken in the same
    # second as the backup being restored does not collide with it.
    final = out_dir / f"{BACKUP_PREFIX}{stamp}-{label}"
    dump_name = f"ownchart-{stamp}.dump"
    data_name = f"data-{stamp}.tar.gz"

    if dry_run:
        ctx.info("Dry run: nothing will be written.")
        ctx.info(f"  1. create {out_dir} (mode 0700) and a private staging directory")
        ctx.info("  2. start postgres alone if it is not running and wait for it")
        ctx.info("  3. read the alembic revision stamped in the database")
        ctx.info(f"  4. pg_dump --format=custom inside the postgres container -> {dump_name}")
        ctx.info("  5. pg_restore --list and a full read of the dump to verify it")
        if include_data:
            ctx.info(f"  6. tar {ctx.data_dir} (without postgres/ and backups/) -> {data_name}")
        ctx.info("  7. write manifest.json with sha256 checksums, files 0600")
        ctx.info(f"  8. move the staging directory to {final}")
        return None

    if final.exists():
        raise BackupError(f"{final} already exists; another backup ran this second")
    if include_data and ctx.data_dir.absolute().is_relative_to(out_dir.absolute()):
        raise BackupError(
            "--include-data needs an output directory that does not contain the data directory"
        )

    try:
        ensure_private_dir(out_dir)
    except OSError as exc:
        raise BackupError(f"cannot create {out_dir}: {exc.strerror or exc}") from exc

    need = newest_dump_size(out_dir) * 3 // 2
    free = shutil.disk_usage(out_dir).free
    if need and free < need:
        raise BackupError(
            f"only {free // 1024} KB free in {out_dir}; need about {need // 1024} KB "
            "(1.5x the last dump). Remove old backups by hand first."
        )

    staging = Path(tempfile.mkdtemp(prefix=f"{STAGING_PREFIX}{stamp}.", dir=out_dir))
    try:
        os.chmod(staging, 0o700)
        ctx.compose.ensure_postgres(sleep=ctx.sleep, tries=ctx.pg_wait_tries)
        rev = ctx.compose.db_alembic_rev()

        dump = staging / dump_name
        ctx.info(f"-> pg_dump (custom format) -> {final / dump_name}")
        fd = open_private(dump)
        with os.fdopen(fd, "wb") as fh:
            result = ctx.compose.pg_sh(PG_DUMP, stdout=fh, timeout=None)
            fh.flush()
            os.fsync(fh.fileno())
        if not result.ok:
            raise BackupError(f"pg_dump failed: {ctx.compose.redact.stderr_line(result)}")
        if dump.stat().st_size == 0:
            raise BackupError("pg_dump produced an empty file")
        entries = verify_dump(ctx, dump)
        ctx.info(f"-> dump verified ({entries} archive entries)")

        files = [{"name": dump_name, "kind": "postgres-dump"}]
        if include_data:
            ctx.info(f"-> archiving {ctx.data_dir} (without postgres/ and backups/)")
            try:
                _tar_data(ctx.data_dir, staging / data_name, out_dir)
            except (OSError, tarfile.TarError) as exc:
                raise BackupError(f"archiving the data directory failed: {exc}") from exc
            files.append({"name": data_name, "kind": "data-tar-gz"})

        checksums: dict[str, str] = {}
        manifest_files: list[dict[str, object]] = []
        for entry in files:
            p = staging / entry["name"]
            digest = sha256_file(p)
            checksums[entry["name"]] = digest
            manifest_files.append({**entry, "sha256": digest, "bytes": p.stat().st_size})

        write_manifest(
            staging / MANIFEST_NAME,
            {
                "format": MANIFEST_FORMAT,
                "format_version": MANIFEST_FORMAT_VERSION,
                "version": VERSION,
                "created_at": (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "label": label,
                "alembic_rev": rev,
                "includes_data": include_data,
                "files": manifest_files,
            },
        )
        if final.exists():
            raise BackupError(f"{final} already exists; another backup ran this second")
        os.rename(staging, final)
    except ComposeError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise BackupError(str(exc)) from exc
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    ctx.info(f"Backup complete: {final}")
    if rev is None:
        ctx.info("  note: the database has no alembic_version table (never migrated)")
    return BackupResult(final, final / dump_name, rev, checksums)
