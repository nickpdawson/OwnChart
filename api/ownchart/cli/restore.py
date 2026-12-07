"""``ownchart restore``: replace the live database with a backup.

Order, each step gating the next:

1. Check the backup on disk: manifest sha256 for every file it lists and
   the pg_dump header. Nothing is contacted yet.
2. Start postgres if needed and read the dump through ``pg_restore``
   (``--list`` plus a full read). The live database is untouched.
3. Stop api and worker.
4. Take a safety backup of the live database (``--skip-safety-backup``
   skips it). If it fails, api and worker are started again.
5. Drop and recreate the application database, restore the dump in one
   transaction.
6. Check the restored alembic revision against the manifest.
7. Start api and worker (compose runs the one-shot ``migrate`` first, so
   an older backup is brought up to the image's head) and wait for
   ``/readyz``.

A failure or interrupt after step 4 leaves api and worker stopped and
prints the safety backup to restore. The data directory archive from
``--include-data`` is never extracted; restore says so.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from ownchart.cli.backup import (
    MANIFEST_FORMAT,
    MANIFEST_NAME,
    BackupError,
    run_backup,
    sha256_file,
    verify_dump,
)
from ownchart.cli.compose import (
    PG_RECREATE_DB,
    PG_RESTORE,
    PGDUMP_MAGIC,
    REV_RE,
    ComposeError,
    Context,
    wait_readyz,
)

CONFIRM_FLAG = "--yes-i-understand-this-overwrites-data"


class RestoreError(RuntimeError):
    pass


@dataclass(frozen=True)
class CheckedBackup:
    dump: Path
    manifest: dict[str, object] | None
    data_archive: Path | None = None

    @property
    def alembic_rev(self) -> str | None:
        if self.manifest is None:
            return None
        rev = self.manifest.get("alembic_rev")
        return rev if isinstance(rev, str) else None


def _load_manifest(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RestoreError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("format") != MANIFEST_FORMAT:
        raise RestoreError(f"{path} is not an OwnChart backup manifest")
    if not isinstance(data.get("files"), list):
        raise RestoreError(f"{path} has no file list")
    return data


def _verify_manifest_files(
    directory: Path, manifest: dict[str, object]
) -> tuple[Path, Path | None]:
    """Check every listed file's sha256 and the revision's shape.
    Returns the postgres dump and the data archive, if any."""
    rev = manifest.get("alembic_rev")
    if rev is not None and not (isinstance(rev, str) and REV_RE.match(rev)):
        raise RestoreError("manifest alembic_rev is not a revision id")
    files = manifest.get("files")
    assert isinstance(files, list)
    dumps: list[Path] = []
    archives: list[Path] = []
    for entry in files:
        if not isinstance(entry, dict):
            raise RestoreError("manifest file entry is not an object")
        name, expected = entry.get("name"), entry.get("sha256")
        if not isinstance(name, str) or not isinstance(expected, str):
            raise RestoreError("manifest file entry lacks a name or sha256")
        # Names are bare file names written by `ownchart backup`; anything
        # else (a path, ..) could point outside the backup directory.
        if name != Path(name).name or name in {"", ".", ".."}:
            raise RestoreError(f"manifest names a file outside the backup: {name!r}")
        target = directory / name
        if not target.is_file():
            raise RestoreError(f"{name} is listed in the manifest but missing")
        actual = sha256_file(target)
        if actual != expected.lower():
            raise RestoreError(f"checksum mismatch for {name}: the backup is damaged or altered")
        if entry.get("kind") == "postgres-dump":
            dumps.append(target)
        elif entry.get("kind") == "data-tar-gz":
            archives.append(target)
    if len(dumps) != 1:
        raise RestoreError(f"manifest lists {len(dumps)} database dumps, expected 1")
    return dumps[0], (archives[0] if archives else None)


def check_backup(path: Path, warn: list[str]) -> CheckedBackup:
    """Local checks only: manifest, checksums, dump header."""
    if path.is_dir():
        manifest_path = path / MANIFEST_NAME
        if not manifest_path.is_file():
            raise RestoreError(f"{path} has no {MANIFEST_NAME}")
        manifest = _load_manifest(manifest_path)
        dump, archive = _verify_manifest_files(path, manifest)
    elif path.is_file():
        sibling = path.parent / MANIFEST_NAME
        manifest = None
        archive = None
        if sibling.is_file():
            manifest = _load_manifest(sibling)
            dump, archive = _verify_manifest_files(path.parent, manifest)
            if dump.resolve() != path.resolve():
                raise RestoreError(f"{path.name} is not the dump listed in {sibling}")
        else:
            dump = path
            warn.append("no manifest.json next to the dump: checksum not verified")
    else:
        raise RestoreError(f"{path} does not exist")
    with dump.open("rb") as fh:
        if fh.read(len(PGDUMP_MAGIC)) != PGDUMP_MAGIC:
            raise RestoreError(f"{dump.name} is not a pg_dump custom-format archive")
    return CheckedBackup(dump, manifest, archive)


def run_restore(
    ctx: Context,
    backup_path: Path,
    *,
    confirmed: bool,
    dry_run: bool = False,
    skip_safety_backup: bool = False,
) -> int:
    if not confirmed and not dry_run:
        ctx.error(
            "Refusing to restore: this replaces the whole database. "
            f"Re-run with {CONFIRM_FLAG}, or use --dry-run to check the backup."
        )
        return 2

    warnings: list[str] = []
    try:
        checked = check_backup(backup_path, warnings)
    except RestoreError as exc:
        ctx.error(f"Backup check failed: {exc}")
        return 1
    for w in warnings:
        ctx.info(f"warning: {w}")
    ctx.info(
        f"Backup checked: {checked.dump.name}"
        + (f" (alembic {checked.alembic_rev})" if checked.alembic_rev else "")
    )

    if checked.data_archive is not None:
        ctx.info(
            f"note: {checked.data_archive.name} (data directory archive) is not extracted by "
            "restore; only the database is replaced. Extract it by hand if evidence files "
            "must match this backup."
        )

    if dry_run:
        ctx.info("Dry run: nothing was stopped or changed. A real restore would:")
        ctx.info("  1. start postgres if needed and read the dump with pg_restore")
        ctx.info("  2. stop api and worker")
        if skip_safety_backup:
            ctx.info("  3. (safety backup skipped)")
        else:
            ctx.info(f"  3. back up the live database to {ctx.backup_dir}")
        ctx.info("  4. drop and recreate the database, restore the dump in one transaction")
        ctx.info("  5. check the restored alembic revision")
        ctx.info("  6. start api and worker (migrate runs first) and wait for /readyz")
        return 0

    compose = ctx.compose
    try:
        compose.ensure_postgres(sleep=ctx.sleep, tries=ctx.pg_wait_tries)
        verify_dump(ctx, checked.dump)
    except (ComposeError, BackupError) as exc:
        ctx.error(f"Restore aborted before any change: {exc}")
        return 1
    ctx.info("-> dump readable by pg_restore")

    def restart_app() -> None:
        if not compose.run("up", "-d", "--no-build", "api", "worker", timeout=900).ok:
            ctx.error("api/worker may still be stopped; start them with docker compose up -d")

    # Stop first so the safety backup holds every write up to the restore.
    ctx.info("-> stopping api and worker")
    try:
        stop = compose.run("stop", "api", "worker", timeout=300)
    except BaseException:
        ctx.error("Restore interrupted while stopping api/worker; the database was not changed.")
        restart_app()
        raise
    if not stop.ok:
        ctx.error(f"Restore aborted: could not stop api/worker: {compose.redact.stderr_line(stop)}")
        restart_app()
        return 1

    safety: Path | None = None
    if not skip_safety_backup:
        ctx.info("-> safety backup of the live database")
        try:
            result = run_backup(ctx, label="pre-restore")
        except BackupError as exc:
            ctx.error(f"Restore aborted: safety backup failed: {exc}")
            ctx.error("The database was not changed; restarting api and worker.")
            restart_app()
            return 1
        except BaseException:
            ctx.error("Restore interrupted during the safety backup; the database was not changed.")
            restart_app()
            raise
        assert result is not None
        safety = result.path

    def recovery_hint() -> None:
        if safety is not None:
            ctx.error(f"To go back: ownchart restore {safety} {CONFIRM_FLAG}")
        else:
            ctx.error("No safety backup was taken (--skip-safety-backup).")

    def after_failure(message: str) -> int:
        ctx.error(message)
        ctx.error("api and worker are stopped.")
        recovery_hint()
        return 1

    try:
        ctx.info("-> recreating the database")
        recreate = compose.pg_sh(PG_RECREATE_DB, timeout=None)
        if not recreate.ok:
            return after_failure(
                f"Recreating the database failed: {compose.redact.stderr_line(recreate)}"
            )

        ctx.info("-> pg_restore")
        with checked.dump.open("rb") as fh:
            restored = compose.pg_sh(PG_RESTORE, stdin=fh, timeout=None)
        if not restored.ok:
            return after_failure(f"pg_restore failed: {compose.redact.stderr_line(restored)}")

        try:
            rev = compose.db_alembic_rev()
        except ComposeError as exc:
            return after_failure(f"Restored, but reading the revision failed: {exc}")
        expected = checked.alembic_rev
        if expected is not None and rev != expected:
            return after_failure(
                f"Restored revision {rev} does not match the manifest's {expected}"
            )
        ctx.info(f"-> restored at alembic {rev or '(none)'}")

        ctx.info("-> starting api and worker (migrate runs first)")
        up = compose.run("up", "-d", "--no-build", "api", "worker", timeout=None)
        if not up.ok:
            ctx.error(f"Starting api/worker failed: {compose.redact.stderr_line(up)}")
            ctx.error(
                "If migrate failed, the backup may be newer than this image's migrations."
            )
            recovery_hint()
            return 1
    except BaseException:
        ctx.error("Restore stopped part way; the database may be empty or partly restored.")
        ctx.error("api and worker are stopped.")
        recovery_hint()
        raise

    ready = wait_readyz(
        ctx.http_get,
        ctx.api_port,
        attempts=ctx.readyz_attempts,
        interval=ctx.readyz_interval,
        sleep=ctx.sleep,
    )
    if not ready.ok:
        ctx.error(f"Restore finished but /readyz is not ok: {ready.summary()}")
        recovery_hint()
        return 1
    ctx.info(f"Restore complete. /readyz ok.{f' Safety backup: {safety}' if safety else ''}")
    return 0
