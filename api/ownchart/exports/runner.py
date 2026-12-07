"""Export rendering: snapshot → files on disk, under a hard size cap.

The worker job (``workers/export_job.py``) owns the lifecycle: claim,
progress, completion, failure, audit. This module owns the bytes:

  * ``render_export_file`` streams one mapper's output into the run's
    own staging directory ``<data_dir>/exports/<job_id>/.run-<claim>/``
    through a ``.part`` file, counting bytes as it goes. Staging is per
    run, so two runs of one job (a recovered job racing a run that is
    still alive) never touch each other's files; cleanup removes only the
    caller's staging directory.
  * ``publish_run`` moves a finished run's files into the job directory.
    The worker calls it only while it holds the row lock and its claim.
  * The cap is checked before each block is written, so an export that
    would exceed it stops at the first block over the line, never with a
    full-size file on disk. The partial ``.part`` file is removed on any
    failure or cancellation. The cap bounds disk; the snapshot and the
    text mapper's line list are still built in memory first.

Error strings carry the cap and a class name only. Mapper or filesystem
messages can echo record text, and ``error_message`` is returned to
clients.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import threading
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from .mappers import (
    iter_canonical_ownchart_json,
    iter_human_readable_txt,
    iter_pictal_health_json,
)
from .snapshot import ExportSnapshot

log = logging.getLogger("ownchart.exports.runner")


_FILENAME_FOR_TYPE: dict[str, str] = {
    "ownchart_json": "ownchart_json.json",
    "txt": "packet.txt",
    "pictal_json": "pictal_health.json",
}

# Mapper text is joined into blocks of about this many bytes before the
# cap check and the write. The cap can be overshot in memory by at most
# one block; nothing past the cap reaches disk.
_BLOCK_BYTES = 1024 * 1024
_MIB = 1024 * 1024

SIZE_LIMIT_CODE = "ExportSizeLimitExceeded"


class ExportSizeLimitExceeded(Exception):
    """The export grew past ``export_max_bytes``. The message is safe to
    show to the user: it names the cap and nothing from the record."""

    code = SIZE_LIMIT_CODE

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        super().__init__(
            f"Export exceeds the maximum allowed size of {max_bytes // _MIB} MB."
        )


class ExportPathError(Exception):
    """The export directory is not a plain directory (e.g. a symlink)."""


class ExportCancelled(Exception):
    """Raised inside the render thread when the job was cancelled
    (worker shutdown, job timeout, user delete)."""


@dataclass(frozen=True)
class RenderedFile:
    file_type: str
    path: Path
    byte_size: int
    sha256: str


def file_types_for(requested_format: str) -> list[str]:
    """Files one job produces. ``all`` is the canonical JSON plus the
    text packet; Pictal JSON is opt-in only."""
    if requested_format == "all":
        return ["ownchart_json", "txt"]
    if requested_format not in _FILENAME_FOR_TYPE:
        raise ValueError("unknown requested_format")
    return [requested_format]


def _exports_root(data_dir: Path) -> Path:
    return Path(data_dir) / "exports"


def _job_dir(data_dir: Path, job_id: uuid.UUID) -> Path:
    # job_id is a UUID, never user text, so the path cannot escape
    # <data_dir>/exports.
    return _exports_root(data_dir) / str(uuid.UUID(str(job_id)))


def _text_chunks(file_type: str, snapshot: ExportSnapshot) -> Iterator[str]:
    if file_type == "ownchart_json":
        return iter_canonical_ownchart_json(snapshot)
    if file_type == "txt":
        return iter_human_readable_txt(snapshot)
    if file_type == "pictal_json":
        return iter_pictal_health_json(snapshot)
    raise ValueError("unknown file_type")


def _blocks(pieces: Iterable[str], cancel: threading.Event | None) -> Iterator[bytes]:
    """Join mapper text into ~1 MiB UTF-8 blocks, checking for
    cancellation between pieces."""
    buf: list[str] = []
    size = 0
    for piece in pieces:
        if cancel is not None and cancel.is_set():
            raise ExportCancelled()
        buf.append(piece)
        # len(str) undercounts UTF-8 bytes; the exact count is taken on
        # the encoded block below, so this only decides when to flush.
        size += len(piece)
        if size >= _BLOCK_BYTES:
            yield "".join(buf).encode("utf-8")
            buf.clear()
            size = 0
    if buf:
        yield "".join(buf).encode("utf-8")


def write_capped(
    final_path: Path,
    blocks: Iterable[bytes],
    *,
    budget: int,
    max_bytes: int,
    cancel: threading.Event | None = None,
) -> tuple[int, str]:
    """Write ``blocks`` to ``final_path`` through a ``.part`` file.

    ``budget`` is what is left of ``max_bytes`` for this file. Raises
    ``ExportSizeLimitExceeded`` before writing the first block that
    would cross it. The ``.part`` file is opened with O_EXCL|O_NOFOLLOW
    (a planted file or symlink is refused, not followed) and removed on
    any exception. Returns (byte_size, sha256 hex).
    """
    part = final_path.with_name(final_path.name + ".part")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(part, flags, 0o600)
    total = 0
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as fh:
            for block in blocks:
                if cancel is not None and cancel.is_set():
                    raise ExportCancelled()
                if total + len(block) > budget:
                    raise ExportSizeLimitExceeded(max_bytes)
                total += len(block)
                digest.update(block)
                fh.write(block)
        os.replace(part, final_path)
    except BaseException:
        try:
            part.unlink()
        except FileNotFoundError:
            pass
        raise
    return total, digest.hexdigest()


_RUN_PREFIX = ".run-"


def _run_dir(data_dir: Path, job_id: uuid.UUID, claim: str) -> Path:
    if not claim.isalnum():
        raise ExportPathError()
    return _job_dir(data_dir, job_id) / f"{_RUN_PREFIX}{claim}"


def prepare_run_dir(*, data_dir: Path, job_id: uuid.UUID, claim: str) -> Path:
    """Create an empty staging directory for one run. Other runs'
    staging directories are left alone."""
    job_dir = _job_dir(data_dir, job_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    if job_dir.is_symlink() or not job_dir.is_dir():
        raise ExportPathError()
    run_dir = _run_dir(data_dir, job_id, claim)
    discard_run_dir(data_dir=data_dir, job_id=job_id, claim=claim)
    run_dir.mkdir(mode=0o700)
    return run_dir


def discard_run_dir(*, data_dir: Path, job_id: uuid.UUID, claim: str) -> None:
    """Remove one run's staging directory. Tolerates it being gone."""
    run_dir = _run_dir(data_dir, job_id, claim)
    if run_dir.is_symlink():
        run_dir.unlink(missing_ok=True)
        return
    shutil.rmtree(run_dir, ignore_errors=True)


def publish_run(
    *, data_dir: Path, job_id: uuid.UUID, claim: str, files: list[RenderedFile],
) -> list[RenderedFile]:
    """Move a run's files into the job directory and drop its staging
    directory. Returns the files at their published paths."""
    job_dir = _job_dir(data_dir, job_id)
    out: list[RenderedFile] = []
    for f in files:
        final = job_dir / _FILENAME_FOR_TYPE[f.file_type]
        os.replace(f.path, final)
        out.append(RenderedFile(f.file_type, final, f.byte_size, f.sha256))
    discard_run_dir(data_dir=data_dir, job_id=job_id, claim=claim)
    return out


def render_export_file(
    snapshot: ExportSnapshot,
    *,
    file_type: str,
    out_dir: Path,
    budget: int,
    max_bytes: int,
    cancel: threading.Event | None = None,
) -> RenderedFile:
    """Render one file type into ``out_dir`` within ``budget`` bytes.
    Blocking; run it with ``asyncio.to_thread``."""
    final_path = out_dir / _FILENAME_FOR_TYPE[file_type]
    size, sha = write_capped(
        final_path,
        _blocks(_text_chunks(file_type, snapshot), cancel),
        budget=budget,
        max_bytes=max_bytes,
        cancel=cancel,
    )
    return RenderedFile(file_type=file_type, path=final_path, byte_size=size, sha256=sha)


def resolve_file_path_for_download(
    *, data_dir: Path, job_id: uuid.UUID, file_type: str,
) -> Path:
    """Compute the on-disk path the route's download handler streams
    from. Pure helper so the route doesn't reach into the runner's
    private layout. Raises KeyError on unknown file_type."""
    return _job_dir(data_dir, job_id) / _FILENAME_FOR_TYPE[file_type]


def delete_job_files_on_disk(
    *, data_dir: Path, job_id: uuid.UUID,
) -> int:
    """Remove an export job's on-disk directory and every file
    inside, including ``.part`` files from an interrupted run. Returns
    the number of files unlinked. Used by DELETE /api/exports/{id},
    the worker's failure and cancellation paths, and the 72h purge.

    Tolerant: missing files / directory are not errors. Symlinks are
    unlinked, never followed. Runs' staging directories are removed too.
    """
    job_dir = _job_dir(data_dir, job_id)
    if job_dir.is_symlink():
        job_dir.unlink(missing_ok=True)
        return 0
    if not job_dir.exists():
        return 0
    unlinked = 0
    for p in job_dir.iterdir():
        if p.is_file() or p.is_symlink():
            try:
                p.unlink()
                unlinked += 1
            except FileNotFoundError:
                pass
        elif p.is_dir() and p.name.startswith(_RUN_PREFIX):
            unlinked += sum(1 for c in p.iterdir() if c.is_file())
            shutil.rmtree(p, ignore_errors=True)
    try:
        job_dir.rmdir()
    except OSError:
        # Non-empty (an unexpected subdirectory); leave it for the purge.
        pass
    return unlinked


__all__ = [
    "SIZE_LIMIT_CODE",
    "ExportCancelled",
    "ExportPathError",
    "ExportSizeLimitExceeded",
    "RenderedFile",
    "delete_job_files_on_disk",
    "discard_run_dir",
    "file_types_for",
    "prepare_run_dir",
    "publish_run",
    "render_export_file",
    "resolve_file_path_for_download",
    "write_capped",
]
