"""Durable on-disk deletion for health-data files (P1-13).

Account deletion commits the database purge first and removes files
after, so a rolled-back deletion never deletes files a surviving row
still points at. Until now a failed unlink after that commit was logged
and forgotten, leaving health data on disk with nothing pointing at it.

This module makes the file half durable:

- ``remove_paths`` deletes evidence blobs, page-render directories and
  export directories, and only those: every path must resolve under
  ``<data_dir>/evidence``, ``<data_dir>/renders`` or ``<data_dir>/exports``.
- Whatever it could not remove is written to ``<data_dir>/deletion-ledger/``
  as a small JSON file. Entries hold vault paths only, which are content
  hashes and row UUIDs, never names or text.
- The worker retries the ledger on startup and twice an hour
  (``workers/deletion_ledger_job.py``) and deletes an entry once every
  path in it is gone.
- ``sweep_orphan_dirs`` removes render and export directories whose row
  no longer exists, which also catches files a deletion raced with a
  running render or export job.
"""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .config import get_settings
from .logger import get_logger

log = get_logger("ownchart.core.deletion_ledger")

LEDGER_DIRNAME = "deletion-ledger"
ALLOWED_ROOTS = ("evidence", "renders", "exports")
# A render or export directory with no row is only removed once it is this
# old, so a sweep never races an upload or job that has written files but
# not yet committed its row.
ORPHAN_MIN_AGE_SECONDS = 60 * 60


@dataclass
class RemovalResult:
    removed: list[str] = field(default_factory=list)   # existed, now gone
    absent: list[str] = field(default_factory=list)    # already gone
    failed: list[str] = field(default_factory=list)    # still on disk
    refused: list[str] = field(default_factory=list)   # outside the data roots


def _data_dir() -> Path:
    return Path(get_settings().data_dir)


def ledger_dir(data_dir: Path | None = None) -> Path:
    return (data_dir or _data_dir()) / LEDGER_DIRNAME


def _allowed(path: Path, data_dir: Path) -> bool:
    """True when ``path`` sits strictly inside one of the allowed roots."""
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for name in ALLOWED_ROOTS:
        root = (data_dir / name).resolve()
        if root in resolved.parents:
            return True
    return False


def _remove_one(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def remove_paths(paths: Iterable[str], *, data_dir: Path | None = None) -> RemovalResult:
    """Delete each path (file or directory). Never raises.

    Paths outside the allowed roots are refused and never touched, so a
    corrupt ``storage_uri`` cannot delete arbitrary files.
    """
    base = data_dir or _data_dir()
    result = RemovalResult()
    for raw in sorted(set(paths)):
        path = Path(raw)
        if not _allowed(path, base):
            result.refused.append(raw)
            log.warning("deletion_path_outside_data_roots", path=raw)
            continue
        if not (path.exists() or path.is_symlink()):
            result.absent.append(raw)
            continue
        try:
            _remove_one(path)
        except Exception as exc:  # noqa: BLE001
            result.failed.append(raw)
            log.warning("deletion_unlink_failed", path=raw, error_type=type(exc).__name__)
            continue
        if path.exists() or path.is_symlink():
            result.failed.append(raw)
        else:
            result.removed.append(raw)
    return result


def record_pending(paths: list[str], *, reason: str, data_dir: Path | None = None) -> Path | None:
    """Write a ledger entry for paths that still need deleting.

    ``reason`` is a fixed code from the caller (``account_deletion``).
    Returns the entry path, or None when there was nothing to record or the
    entry itself could not be written (logged loudly: the paths are in the
    log line, so an operator can still finish the job).
    """
    if not paths:
        return None
    directory = ledger_dir(data_dir)
    entry = {
        "created_at": datetime.now(UTC).isoformat(),
        "reason": reason,
        "paths": sorted(set(paths)),
    }
    name = f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex}.json"
    target = directory / name
    try:
        directory.mkdir(parents=True, exist_ok=True)
        tmp = directory / f".{name}.tmp"
        tmp.write_text(json.dumps(entry), encoding="utf-8")
        os.replace(tmp, target)
    except Exception as exc:  # noqa: BLE001
        log.error(
            "deletion_ledger_write_failed",
            error_type=type(exc).__name__,
            reason=reason,
            pending_paths=entry["paths"],
        )
        return None
    log.warning("deletion_ledger_recorded", entry=name, reason=reason, pending=len(paths))
    return target


def pending_entries(data_dir: Path | None = None) -> list[Path]:
    directory = ledger_dir(data_dir)
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.glob("*.json") if p.is_file())


def retry_ledger(*, data_dir: Path | None = None) -> dict[str, int]:
    """Retry every ledger entry; drop entries whose paths are all gone."""
    base = data_dir or _data_dir()
    stats = {"entries": 0, "cleared": 0, "removed": 0, "still_pending": 0}
    for entry_path in pending_entries(base):
        stats["entries"] += 1
        try:
            entry = json.loads(entry_path.read_text(encoding="utf-8"))
            paths = [str(p) for p in entry.get("paths", [])]
        except Exception as exc:  # noqa: BLE001
            log.warning("deletion_ledger_entry_unreadable", entry=entry_path.name,
                        error_type=type(exc).__name__)
            stats["still_pending"] += 1
            continue
        result = remove_paths(paths, data_dir=base)
        stats["removed"] += len(result.removed)
        remaining = result.failed
        if remaining:
            stats["still_pending"] += len(remaining)
            entry["paths"] = remaining
            entry["retried_at"] = datetime.now(UTC).isoformat()
            tmp = entry_path.with_name(f".{entry_path.name}.tmp")
            try:
                tmp.write_text(json.dumps(entry), encoding="utf-8")
                os.replace(tmp, entry_path)
            except Exception as exc:  # noqa: BLE001
                log.warning("deletion_ledger_rewrite_failed", entry=entry_path.name,
                            error_type=type(exc).__name__)
            continue
        entry_path.unlink(missing_ok=True)
        stats["cleared"] += 1
    if stats["entries"]:
        log.info("deletion_ledger_retried", **stats)
    return stats


def _uuid_dirs(root: Path) -> list[tuple[uuid.UUID, Path]]:
    if not root.is_dir():
        return []
    out: list[tuple[uuid.UUID, Path]] = []
    for child in root.iterdir():
        if not child.is_dir() or child.is_symlink():
            continue
        try:
            out.append((uuid.UUID(child.name), child))
        except ValueError:
            continue
    return out


def orphan_dirs(
    root: Path, live_ids: set[uuid.UUID], *, now: float | None = None,
    min_age_seconds: int = ORPHAN_MIN_AGE_SECONDS,
) -> list[Path]:
    """UUID-named directories under ``root`` with no live row (pure-ish:
    reads directory names and mtimes only)."""
    stamp = now if now is not None else time.time()
    out: list[Path] = []
    for dir_id, path in _uuid_dirs(root):
        if dir_id in live_ids:
            continue
        try:
            age = stamp - path.stat().st_mtime
        except OSError:
            continue
        if age >= min_age_seconds:
            out.append(path)
    return sorted(out)


def candidate_dir_ids(root_name: str, data_dir: Path | None = None) -> list[uuid.UUID]:
    """UUIDs of the directories under ``<data_dir>/<root_name>``."""
    return [d for d, _ in _uuid_dirs((data_dir or _data_dir()) / root_name)]


__all__ = [
    "ALLOWED_ROOTS",
    "ORPHAN_MIN_AGE_SECONDS",
    "RemovalResult",
    "candidate_dir_ids",
    "ledger_dir",
    "orphan_dirs",
    "pending_entries",
    "record_pending",
    "remove_paths",
    "retry_ledger",
]
