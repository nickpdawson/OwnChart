"""Exports run off the request path, report progress and stop at a size cap (#26).

Covers:
  - Streaming mappers produce exactly the bytes the old one-shot mappers did.
  - The capped writer stops before the first block over the cap, leaves no
    ``.part`` or final file, refuses a planted symlink, and stops reading
    the mapper early (the cap is enforced while rendering, not after).
  - POST /api/exports stores a pending job, audits, commits, queues
    ``run_export`` and returns without building anything inline, with a
    heartbeat coroutine ticking next to it.
  - Redis down: the job runs in-process, renders in a thread, and a small
    export comes back completed with downloadable, no-store files.
  - The worker walks pending → running (snapshot, rendering n/N) →
    completed, writes record-stamped ExportFile rows and EXPORT_COMPLETED.
  - Size cap: failed with a stable, PHI-free message, EXPORT_FAILED, no
    files on disk (including the earlier, under-cap file), download 409.
  - Other failures store a class name only.
  - Attempt cap, cancellation (deploy/timeout), user delete mid-run,
    startup and periodic recovery.
  - Per-record in-flight cap (429), record isolation, demo visitor
    isolation, and the response's progress fields.

No Postgres: sessions are in-memory fakes that evaluate the simple
WHERE clauses these paths issue.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import Update
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BinaryExpression, BooleanClauseList, Null

from ownchart.core.config import get_settings
from ownchart.core.db import get_session
from ownchart.core.demo_session import DEMO_SESSION_COOKIE
from ownchart.exports import job_state, mappers, runner
from ownchart.exports.audit import EXPORT_COMPLETED, EXPORT_FAILED, EXPORT_REQUESTED
from ownchart.exports.snapshot import (
    ExportSnapshot,
    _SnapshotFact,
    _SnapshotRecord,
)
from ownchart.models.audit_event import AuditEvent
from ownchart.models.export_file import ExportFile
from ownchart.models.export_job import ExportJob
from ownchart.routes import exports as exports_route
from ownchart.tests.conftest import authed_client
from ownchart.workers import export_job

PHI_MARKER = "ZEBRA_PHI_MARKER"


# ---------------------------------------------------------------------------
# Fakes


def _match(obj: Any, clause: Any) -> bool:
    if clause is None:
        return True
    if isinstance(clause, BooleanClauseList):
        return all(_match(obj, c) for c in clause.clauses)
    if isinstance(clause, BinaryExpression):
        left: Any = clause.left
        value = getattr(obj, left.key)
        right = clause.right
        rv: Any = None if isinstance(right, Null) else getattr(right, "value", None)
        op = clause.operator
        if op is operators.eq:
            return bool(value == rv)
        if op is operators.in_op:
            return value in rv
        if op is operators.is_:
            return value is None
        if op is operators.is_not:
            return value is not None
    raise AssertionError(f"fake session cannot evaluate {clause!r}")


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalar_one(self) -> Any:
        assert len(self._rows) == 1, self._rows
        return self._rows[0]

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class Store:
    """Shared rows behind every fake session; ``history`` records each
    job's (status, stage, items_done) at every commit."""

    def __init__(self) -> None:
        self.rows: dict[type, list[Any]] = {ExportJob: [], ExportFile: [], AuditEvent: []}
        self.history: list[tuple[uuid.UUID, str, str | None, int]] = []
        self.commits = 0

    def jobs(self) -> list[ExportJob]:
        return list(self.rows[ExportJob])

    def audits(self, event_type: str | None = None) -> list[AuditEvent]:
        return [a for a in self.rows[AuditEvent] if event_type in (None, a.event_type)]

    def files(self) -> list[ExportFile]:
        return list(self.rows[ExportFile])


class FakeSession:
    def __init__(self, store: Store) -> None:
        self.store = store

    def get_bind(self) -> Any:
        raise RuntimeError("no bind in the fake")

    async def execute(self, stmt: Any, params: Any = None) -> _Result:
        if isinstance(stmt, Update):
            values: dict[Any, Any] = dict(stmt._values or {})
            for row in self.store.rows[ExportJob]:
                if _match(row, stmt.whereclause):
                    for col, val in values.items():
                        setattr(row, col.key, val.value)
            return _Result([])
        desc = stmt.column_descriptions[0]
        entity = desc["entity"]
        rows = [r for r in self.store.rows.get(entity, []) if _match(r, stmt.whereclause)]
        if entity is ExportJob:
            rows.sort(key=lambda j: j.requested_at, reverse=True)
        if desc["expr"] is not entity:
            rows = [getattr(r, desc["name"]) for r in rows]
        return _Result(rows)

    def add(self, obj: Any) -> None:
        bucket = self.store.rows.setdefault(type(obj), [])
        if obj not in bucket:
            bucket.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.store.commits += 1
        for j in self.store.rows[ExportJob]:
            st = job_state.run_state(j.filters)
            done = int(st.get("items_done") or 0)
            self.store.history.append((j.id, j.status, st.get("stage"), done))

    async def rollback(self) -> None:
        return None

    async def close(self) -> None:
        return None


def _snapshot(record_id: uuid.UUID, *, facts: int = 3, marker: str = PHI_MARKER) -> ExportSnapshot:
    now = datetime(2026, 1, 2, tzinfo=UTC)
    return ExportSnapshot(
        generated_at=now,
        record=_SnapshotRecord(id=str(record_id), display_name=f"Avery {marker}"),
        facts=[
            _SnapshotFact(
                id=str(uuid.uuid4()),
                fact_type="condition",
                label=f"Condition {i} {marker}",
                description="x" * 200,
                review_state="confirmed",
                created_at=now,
            )
            for i in range(facts)
        ],
    )


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Store:
    s = Store()

    @asynccontextmanager
    async def _session_local() -> AsyncIterator[FakeSession]:
        yield FakeSession(s)

    monkeypatch.setattr(export_job, "SessionLocal", _session_local)
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    monkeypatch.setattr(get_settings(), "export_max_bytes", 250 * 1024 * 1024)
    monkeypatch.setattr(exports_route, "INLINE_WAIT_SECONDS", 0.3)
    snapshots: dict[str, Any] = {"calls": []}

    async def _build(db: Any, *, person_record_id: uuid.UUID, now: Any = None,
                     filters: Any = None) -> ExportSnapshot:
        snapshots["calls"].append({"person_record_id": person_record_id, "filters": filters})
        facts = int(snapshots.get("facts", 3))
        return _snapshot(person_record_id, facts=facts)

    monkeypatch.setattr(export_job, "build_export_snapshot", _build)
    s.snapshots = snapshots  # type: ignore[attr-defined]
    return s


def _job(record_id: uuid.UUID, *, status: str = "pending", fmt: str = "all",
         run: dict[str, Any] | None = None, requested_at: datetime | None = None,
         user_id: uuid.UUID | None = None) -> ExportJob:
    filters: dict[str, Any] = {
        "date_range_kind": "all", "date_range_start": None,
        "date_range_end": None, "domains": ["clinical"],
    }
    filters[job_state.RUN_KEY] = dict(run or {"stage": "queued", "attempts": 0})
    return ExportJob(
        id=uuid.uuid4(),
        person_record_id=record_id,
        user_id=user_id or uuid.uuid4(),
        requested_at=requested_at or datetime.now(UTC),
        requested_format=fmt,
        status=status,
        filters=filters,
    )


def _job_dir(tmp_path: Path, job: ExportJob) -> Path:
    return tmp_path / "exports" / str(job.id)


def _files_under(path: Path) -> list[Path]:
    return [p for p in path.rglob("*") if p.is_file()] if path.exists() else []


# ---------------------------------------------------------------------------
# Mappers and the capped writer


def test_streaming_mappers_match_one_shot_bytes() -> None:
    snap = _snapshot(uuid.uuid4(), facts=5)
    data = snap.model_dump(mode="json")
    data["disclaimer"] = mappers.EXPORT_DISCLAIMER
    legacy = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False,
                        default=mappers._json_default).encode("utf-8")
    assert mappers.canonical_ownchart_json_mapper(snap) == legacy
    assert "".join(mappers.iter_canonical_ownchart_json(snap)).encode() == legacy
    txt = mappers.human_readable_txt_mapper(snap)
    assert txt == ("\n".join(mappers._txt_lines(snap)) + "\n").encode("utf-8")
    pictal = mappers.pictal_health_json_mapper(snap)
    assert json.loads(pictal)["_format"]


def test_write_capped_writes_under_budget(tmp_path: Path) -> None:
    import hashlib
    path = tmp_path / "out.json"
    size, sha = runner.write_capped(path, [b"abc", b"def"], budget=10, max_bytes=10)
    assert (size, sha) == (6, hashlib.sha256(b"abcdef").hexdigest())
    assert path.read_bytes() == b"abcdef"
    assert not (tmp_path / "out.json.part").exists()


def test_write_capped_stops_before_crossing_cap(tmp_path: Path) -> None:
    path = tmp_path / "out.json"
    consumed: list[int] = []

    def _gen() -> Iterator[bytes]:
        for i in range(1000):
            consumed.append(i)
            yield b"x" * 100

    with pytest.raises(runner.ExportSizeLimitExceeded) as exc:
        runner.write_capped(path, _gen(), budget=1050, max_bytes=2 * 1024 * 1024)
    assert len(consumed) == 11, "the writer kept reading past the cap"
    assert not path.exists()
    assert not (tmp_path / "out.json.part").exists()
    assert str(exc.value) == "Export exceeds the maximum allowed size of 2 MB."


def test_write_capped_refuses_planted_symlink(tmp_path: Path) -> None:
    target = tmp_path / "victim.txt"
    target.write_text("keep")
    (tmp_path / "out.json.part").symlink_to(target)
    with pytest.raises(OSError):
        runner.write_capped(tmp_path / "out.json", [b"evil"], budget=100, max_bytes=100)
    assert target.read_text() == "keep"


def test_render_stops_reading_mapper_at_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pieces = 0

    def _chunks(file_type: str, snapshot: Any) -> Iterator[str]:
        nonlocal pieces
        for _ in range(100_000):
            pieces += 1
            yield "y" * 1000

    monkeypatch.setattr(runner, "_text_chunks", _chunks)
    monkeypatch.setattr(runner, "_BLOCK_BYTES", 4096)
    with pytest.raises(runner.ExportSizeLimitExceeded):
        runner.render_export_file(
            _snapshot(uuid.uuid4()), file_type="txt", out_dir=tmp_path,
            budget=20_000, max_bytes=20_000,
        )
    assert pieces < 100, f"mapper ran to {pieces} pieces before the cap stopped it"
    assert list(tmp_path.iterdir()) == []


def test_delete_job_files_removes_part_files(tmp_path: Path) -> None:
    jid = uuid.uuid4()
    d = tmp_path / "exports" / str(jid)
    d.mkdir(parents=True)
    (d / "packet.txt").write_text("a")
    (d / "ownchart_json.json.part").write_text("b")
    assert runner.delete_job_files_on_disk(data_dir=tmp_path, job_id=jid) == 2
    assert not d.exists()


def test_size_cap_setting_default() -> None:
    from ownchart.core.config import Settings
    assert Settings.model_fields["export_max_bytes"].default == 250 * 1024 * 1024


# ---------------------------------------------------------------------------
# Worker


async def test_worker_runs_pending_to_completed_with_progress(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rid = uuid.uuid4()
    job = _job(rid)
    store.rows[ExportJob].append(job)
    threads: set[int] = set()
    real_render = runner.render_export_file

    def _render(*a: Any, **k: Any) -> Any:
        threads.add(threading.get_ident())
        return real_render(*a, **k)

    monkeypatch.setattr(export_job, "render_export_file", _render)
    result = await export_job.run_export({}, str(job.id))

    assert result["status"] == "completed", result
    assert threading.get_ident() not in threads, "render ran on the event loop thread"
    assert job.status == "completed" and job.expires_at is not None
    stages = [(st, stage, done) for (jid, st, stage, done) in store.history if jid == job.id]
    assert ("running", "snapshot", 0) in stages
    assert ("running", "rendering", 0) in stages
    assert ("running", "rendering", 1) in stages
    assert ("running", "rendering", 2) in stages
    assert stages[-1] == ("completed", "completed", 2)
    state = job_state.run_state(job.filters)
    assert state["items_total"] == 2 and state.get("claim") is None
    files = store.files()
    assert {f.file_type for f in files} == {"ownchart_json", "txt"}
    for f in files:
        assert f.person_record_id == rid
        on_disk = runner.resolve_file_path_for_download(
            data_dir=tmp_path, job_id=job.id, file_type=f.file_type)
        assert on_disk.stat().st_size == f.byte_size
    assert state["bytes_written"] == sum(f.byte_size or 0 for f in files)
    assert [a.event_type for a in store.audits()] == [EXPORT_COMPLETED]
    # Snapshot read the job's own record with the user filters only.
    call = store.snapshots["calls"][0]  # type: ignore[attr-defined]
    assert call["person_record_id"] == rid
    assert job_state.RUN_KEY not in call["filters"]


async def test_worker_heartbeat_loop_keeps_ticking(store: Store) -> None:
    store.snapshots["facts"] = 3000  # type: ignore[attr-defined]
    job = _job(uuid.uuid4())
    store.rows[ExportJob].append(job)
    ticks = 0
    stop = asyncio.Event()

    async def _hb() -> None:
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.001)

    hb = asyncio.create_task(_hb())
    await export_job.run_export({}, str(job.id))
    stop.set()
    await hb
    assert job.status == "completed"
    assert ticks >= 3


async def test_size_cap_fails_cleanly_and_removes_every_file(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store.snapshots["facts"] = 400  # type: ignore[attr-defined]
    snap_json = mappers.canonical_ownchart_json_mapper(_snapshot(uuid.uuid4(), facts=400))
    # The JSON file fits; JSON + TXT together do not.
    monkeypatch.setattr(get_settings(), "export_max_bytes", len(snap_json) + 2000)
    monkeypatch.setattr(runner, "_BLOCK_BYTES", 1024)
    job = _job(uuid.uuid4())
    store.rows[ExportJob].append(job)

    result = await export_job.run_export({}, str(job.id))

    assert result == {"status": "failed", "error": "ExportSizeLimitExceeded"}
    assert job.status == "failed" and job.failed_at is not None
    assert job.error_message is not None
    assert job.error_message.startswith("ExportSizeLimitExceeded: Export exceeds the maximum")
    assert PHI_MARKER not in job.error_message
    assert job_state.run_state(job.filters)["error_code"] == "ExportSizeLimitExceeded"
    assert not _job_dir(tmp_path, job).exists(), "partial files left on disk"
    assert store.files() == []
    failed = store.audits(EXPORT_FAILED)
    assert len(failed) == 1 and PHI_MARKER not in json.dumps(failed[0].detail)
    assert store.audits(EXPORT_COMPLETED) == []


async def test_failure_message_is_class_name_only(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(file_type: str, snapshot: Any) -> Iterator[str]:
        yield "partial"
        raise ValueError(f"bad row {PHI_MARKER}")

    monkeypatch.setattr(runner, "_text_chunks", _boom)
    job = _job(uuid.uuid4())
    store.rows[ExportJob].append(job)
    assert (await export_job.run_export({}, str(job.id)))["error"] == "ValueError"
    assert job.error_message == "ValueError"
    assert not _job_dir(tmp_path, job).exists()


async def test_claim_skips_non_pending_and_deleted(store: Store) -> None:
    done = _job(uuid.uuid4(), status="completed")
    gone = _job(uuid.uuid4())
    gone.deleted_at = datetime.now(UTC)
    store.rows[ExportJob] += [done, gone]
    assert (await export_job.run_export({}, str(done.id)))["status"] == "skipped"
    assert (await export_job.run_export({}, str(gone.id)))["status"] == "skipped"
    assert (await export_job.run_export({}, str(uuid.uuid4())))["status"] == "missing"
    assert store.audits() == []


async def test_attempt_cap_abandons_poison_job(store: Store) -> None:
    job = _job(uuid.uuid4(), run={"stage": "queued", "attempts": export_job.MAX_EXPORT_ATTEMPTS})
    store.rows[ExportJob].append(job)
    result = await export_job.run_export({}, str(job.id))
    assert result == {"status": "failed", "error": export_job.ABANDONED}
    assert job.status == "failed" and job.error_message == export_job.ABANDONED
    assert [a.event_type for a in store.audits()] == [EXPORT_FAILED]


async def test_cancelled_run_returns_row_to_pending_without_files(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()

    def _slow(file_type: str, snapshot: Any) -> Iterator[str]:
        for _ in range(100_000):
            started.set()
            time.sleep(0.001)
            yield "z" * 100

    monkeypatch.setattr(runner, "_text_chunks", _slow)
    monkeypatch.setattr(runner, "_BLOCK_BYTES", 256)
    job = _job(uuid.uuid4())
    store.rows[ExportJob].append(job)
    task = asyncio.create_task(export_job.run_export({}, str(job.id)))
    for _ in range(500):
        if started.is_set() and any(_job_dir(tmp_path, job).rglob("*.part")):
            break
        await asyncio.sleep(0.01)
    assert started.is_set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert job.status == "pending"
    state = job_state.run_state(job.filters)
    assert state["attempts"] == 1 and state.get("claim") is None
    assert _files_under(_job_dir(tmp_path, job)) == [], "cancelled run left files behind"
    assert store.audits() == []


async def test_user_delete_mid_run_stops_and_removes_files(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = _job(uuid.uuid4())
    store.rows[ExportJob].append(job)
    real = runner.render_export_file

    def _render_then_delete(*a: Any, **k: Any) -> Any:
        out = real(*a, **k)
        # What DELETE /api/exports/{id} does to an in-flight row.
        now = datetime.now(UTC)
        job.deleted_at = now
        job.status = "failed"
        job.error_message = export_job.CANCELLED
        job.filters = job_state.with_run_state(job.filters, claim=None, stage="failed")
        return out

    monkeypatch.setattr(export_job, "render_export_file", _render_then_delete)
    result = await export_job.run_export({}, str(job.id))
    assert result == {"status": "deleted"}
    assert not _job_dir(tmp_path, job).exists()
    assert store.files() == []
    assert store.audits(EXPORT_COMPLETED) == []


@pytest.mark.parametrize("stale_run_ends", ["finishes", "cancelled"])
async def test_stale_run_never_touches_the_new_runs_files(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale_run_ends: str,
) -> None:
    """Run A is still alive when recovery hands its row to run B (a worker
    restart while the api-process fallback runs). Whatever A does next,
    finishing or being cancelled, B's published export stays intact."""
    job = _job(uuid.uuid4(), fmt="txt")
    store.rows[ExportJob].append(job)
    real_chunks = runner._text_chunks
    a_started = threading.Event()
    release_a = threading.Event()
    calls = 0

    def _chunks(file_type: str, snapshot: Any) -> Iterator[str]:
        nonlocal calls
        calls += 1
        if calls == 1:  # run A: write a little, then stall
            a_started.set()
            yield "A" * 5000
            while not release_a.wait(0.01):
                yield ""
            yield "A" * 5000
            return
        yield from real_chunks(file_type, snapshot)

    monkeypatch.setattr(runner, "_text_chunks", _chunks)
    monkeypatch.setattr(runner, "_BLOCK_BYTES", 1024)
    run_a = asyncio.create_task(export_job.run_export({}, str(job.id)))
    assert await asyncio.to_thread(a_started.wait, 5)
    await asyncio.sleep(0.05)
    # What recovery does to a "running" row it believes is dead.
    job.status = "pending"
    job.filters = job_state.with_run_state(job.filters, claim=None, stage="queued")
    assert (await export_job.run_export({}, str(job.id)))["status"] == "completed"
    published = runner.resolve_file_path_for_download(
        data_dir=tmp_path, job_id=job.id, file_type="txt")
    b_bytes = published.read_bytes()

    if stale_run_ends == "finishes":
        release_a.set()
        assert (await run_a) == {"status": "superseded"}
    else:
        run_a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_a
        release_a.set()

    assert job.status == "completed"
    assert published.read_bytes() == b_bytes and b"AAAA" not in b_bytes
    [row] = store.files()
    assert row.byte_size == len(b_bytes)
    assert _files_under(_job_dir(tmp_path, job)) == [published]


class _Pool:
    def __init__(self) -> None:
        self.jobs: list[tuple[str, str]] = []

    async def enqueue_job(self, name: str, *args: Any) -> None:
        self.jobs.append((name, args[0]))


async def test_startup_recovery(store: Store, tmp_path: Path) -> None:
    rid = uuid.uuid4()
    pending = _job(rid)
    running = _job(rid, status="running", run={"stage": "rendering", "attempts": 1, "claim": "x"})
    poison = _job(rid, status="running", run={"stage": "rendering", "attempts": 2, "claim": "y"})
    deleted = _job(rid, status="running", run={"stage": "rendering", "attempts": 1, "claim": "z"})
    deleted.deleted_at = datetime.now(UTC)
    for j in (poison, deleted):
        _job_dir(tmp_path, j).mkdir(parents=True)
        (_job_dir(tmp_path, j) / "packet.txt.part").write_text("partial")
    store.rows[ExportJob] += [pending, running, poison, deleted]
    pool = _Pool()

    assert await export_job.reenqueue_stranded_exports({"redis": pool}) == 2
    assert sorted(j for _, j in pool.jobs) == sorted([str(pending.id), str(running.id)])
    assert running.status == "pending"
    assert job_state.run_state(running.filters)["attempts"] == 1
    assert poison.status == "failed" and poison.error_message == export_job.ABANDONED
    assert deleted.status == "failed" and deleted.error_message == export_job.CANCELLED
    assert not _job_dir(tmp_path, poison).exists() and not _job_dir(tmp_path, deleted).exists()
    assert [a.subject_id for a in store.audits(EXPORT_FAILED)] == [str(poison.id)]


async def test_sweep_only_takes_stale_rows(store: Store) -> None:
    rid = uuid.uuid4()
    now = datetime.now(UTC)
    fresh_pending = _job(rid, requested_at=now)
    stale_pending = _job(rid, requested_at=now - timedelta(minutes=30))
    live = _job(rid, status="running", run={
        "attempts": 1, "claim": "a", "heartbeat_at": now.isoformat()})
    dead = _job(rid, status="running", run={
        "attempts": 1, "claim": "b",
        "heartbeat_at": (now - export_job.RUNNING_STALE_AFTER - timedelta(minutes=1)).isoformat()})
    store.rows[ExportJob] += [fresh_pending, stale_pending, live, dead]
    pool = _Pool()
    assert await export_job.sweep_stale_exports_cron({"redis": pool}) == 2
    assert {j for _, j in pool.jobs} == {str(stale_pending.id), str(dead.id)}
    assert live.status == "running" and dead.status == "pending"


async def test_recovery_without_pool_is_noop(store: Store) -> None:
    store.rows[ExportJob].append(_job(uuid.uuid4()))
    assert await export_job.recover_exports({}, at_startup=True) == 0


def test_worker_settings_register_export_job_and_sweep() -> None:
    from ownchart.workers.vision_extract_job import WorkerSettings
    names = {getattr(f, "name", getattr(f, "__name__", "")) for f in WorkerSettings.functions}
    assert export_job.TASK_NAME in names
    fn = next(f for f in WorkerSettings.functions if getattr(f, "name", "") == export_job.TASK_NAME)
    assert fn.timeout_s == export_job.EXPORT_JOB_TIMEOUT_SECONDS
    crons = {c.name for c in WorkerSettings.cron_jobs}
    assert any("sweep_stale_exports_cron" in n for n in crons)
    assert export_job.RUNNING_STALE_AFTER > timedelta(seconds=export_job.EXPORT_JOB_TIMEOUT_SECONDS)


async def test_on_startup_runs_export_recovery_even_if_others_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ownchart.workers import vision_extract_job as vej
    calls: list[str] = []

    async def _boom(ctx: Any) -> None:
        raise RuntimeError("down")

    async def _exports(ctx: Any) -> int:
        calls.append("exports")
        return 0

    monkeypatch.setattr(vej, "_reenqueue_stranded_jobs", _boom)
    monkeypatch.setattr(vej, "reenqueue_stranded_pdf_renders", _boom)
    monkeypatch.setattr(vej, "reenqueue_stranded_exports", _exports)
    await vej._on_startup({})
    assert calls == ["exports"]


# ---------------------------------------------------------------------------
# Routes


@asynccontextmanager
async def _client(
    app: FastAPI, store: Store, *, record_id: uuid.UUID, user_id: uuid.UUID | None = None,
    role: str = "owner", cookies: dict[str, str] | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    authed_client(app, role=role, active_record_id=record_id, user_id=user_id)

    async def _db() -> AsyncIterator[FakeSession]:
        yield FakeSession(store)

    app.dependency_overrides[get_session] = _db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t", cookies=cookies) as c:
        yield c


async def test_post_returns_pending_and_queues_without_running(
    app_fixture: FastAPI, store: Store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued: list[tuple[str, int]] = []

    async def _enqueue(job_id: str) -> str:
        queued.append((job_id, store.commits))
        return "arq-1"

    async def _no_inline(*a: Any, **k: Any) -> Any:
        raise AssertionError("export ran inside the request")

    monkeypatch.setattr(exports_route, "enqueue_export", _enqueue)
    monkeypatch.setattr(exports_route, "run_export", _no_inline)
    monkeypatch.setattr(export_job, "build_export_snapshot", _no_inline)
    rid = uuid.uuid4()
    ticks = 0
    stop = asyncio.Event()

    async def _hb() -> None:
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.005)

    hb = asyncio.create_task(_hb())
    t0 = time.monotonic()
    async with _client(app_fixture, store, record_id=rid) as c:
        r = await c.post("/api/exports", json={"requested_format": "all"})
    elapsed = time.monotonic() - t0
    stop.set()
    await hb

    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "pending" and body["stage"] == "queued"
    assert body["progress_pct"] == 0 and body["files"] == []
    assert body["max_bytes"] == get_settings().export_max_bytes
    assert job_state.RUN_KEY not in body["filters"]
    assert queued == [(body["id"], 1)], "job must be committed before it is queued"
    assert elapsed < 2.0
    assert ticks >= 5
    [job] = store.jobs()
    assert job.person_record_id == rid and job.status == "pending"
    assert [a.event_type for a in store.audits()] == [EXPORT_REQUESTED]


async def test_post_falls_back_in_process_when_redis_down(
    app_fixture: FastAPI, store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _down(job_id: str) -> str:
        raise ConnectionError("redis down")

    monkeypatch.setattr(exports_route, "enqueue_export", _down)
    rid = uuid.uuid4()
    async with _client(app_fixture, store, record_id=rid) as c:
        r = await c.post("/api/exports", json={"requested_format": "all"})
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["status"] == "completed", body
        assert body["progress_pct"] == 100 and body["stage"] == "completed"
        assert {f["file_type"] for f in body["files"]} == {"ownchart_json", "txt"}
        assert body["bytes_written"] == sum(f["byte_size"] for f in body["files"])
        d = await c.get(f"/api/exports/{body['id']}/download", params={"file_type": "txt"})
        assert d.status_code == 200
        assert d.headers["cache-control"] == "no-store"
        assert PHI_MARKER in d.text


async def test_size_cap_job_refuses_download(
    app_fixture: FastAPI, store: Store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _down(job_id: str) -> str:
        raise ConnectionError("redis down")

    monkeypatch.setattr(exports_route, "enqueue_export", _down)
    monkeypatch.setattr(get_settings(), "export_max_bytes", 100)
    rid = uuid.uuid4()
    async with _client(app_fixture, store, record_id=rid) as c:
        r = await c.post("/api/exports", json={"requested_format": "txt"})
        body = r.json()
        assert body["status"] == "failed"
        assert body["error_code"] == "ExportSizeLimitExceeded"
        assert PHI_MARKER not in r.text
        d = await c.get(f"/api/exports/{body['id']}/download", params={"file_type": "txt"})
        assert d.status_code == 409


async def test_in_flight_cap_returns_429_per_record(
    app_fixture: FastAPI, store: Store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _enqueue(job_id: str) -> str:
        return "arq"

    monkeypatch.setattr(exports_route, "enqueue_export", _enqueue)
    monkeypatch.setattr(exports_route, "INLINE_WAIT_SECONDS", 0.0)
    rid, other = uuid.uuid4(), uuid.uuid4()
    store.rows[ExportJob] += [_job(rid), _job(rid, status="running")]
    deleted = _job(other)
    deleted.deleted_at = datetime.now(UTC)
    store.rows[ExportJob] += [_job(other), deleted]
    async with _client(app_fixture, store, record_id=rid) as c:
        r = await c.post("/api/exports", json={})
    assert r.status_code == 429
    assert r.json()["detail"]["code"] == "export_in_progress"
    async with _client(app_fixture, store, record_id=other) as c:
        r = await c.post("/api/exports", json={})
    assert r.status_code == 201, "another record's jobs or a deleted job must not count"


async def test_routes_are_record_scoped(
    app_fixture: FastAPI, store: Store,
) -> None:
    rid, other = uuid.uuid4(), uuid.uuid4()
    theirs = _job(other)
    store.rows[ExportJob].append(theirs)
    async with _client(app_fixture, store, record_id=rid) as c:
        assert (await c.get("/api/exports")).json() == []
        assert (await c.get(f"/api/exports/{theirs.id}")).status_code == 404
        assert (await c.delete(f"/api/exports/{theirs.id}")).status_code == 404
        d = await c.get(f"/api/exports/{theirs.id}/download", params={"file_type": "txt"})
        assert d.status_code == 404
    assert theirs.deleted_at is None


async def test_viewer_cannot_create(app_fixture: FastAPI, store: Store) -> None:
    async with _client(app_fixture, store, record_id=uuid.uuid4(), role="viewer") as c:
        assert (await c.post("/api/exports", json={})).status_code == 403
    assert store.jobs() == []


async def test_delete_pending_job_cancels_it(
    app_fixture: FastAPI, store: Store,
) -> None:
    rid = uuid.uuid4()
    job = _job(rid)
    store.rows[ExportJob].append(job)
    async with _client(app_fixture, store, record_id=rid) as c:
        assert (await c.delete(f"/api/exports/{job.id}")).status_code == 204
        assert (await c.get(f"/api/exports/{job.id}")).status_code == 404
    assert job.deleted_at is not None
    assert job.status == "failed" and job.error_message == export_job.CANCELLED
    assert job_state.run_state(job.filters)["error_code"] == export_job.CANCELLED
    # A cancelled row is never claimed.
    assert (await export_job.run_export({}, str(job.id)))["status"] == "skipped"


async def test_list_exposes_progress_fields(app_fixture: FastAPI, store: Store) -> None:
    rid = uuid.uuid4()
    running = _job(rid, status="running", run={
        "stage": "rendering", "items_total": 2, "items_done": 1,
        "bytes_written": 1234, "attempts": 1, "claim": "secret"})
    legacy = _job(rid, status="completed")
    legacy.filters = None
    store.rows[ExportJob] += [running, legacy]
    async with _client(app_fixture, store, record_id=rid) as c:
        rows = {r["id"]: r for r in (await c.get("/api/exports")).json()}
    r = rows[str(running.id)]
    assert (r["stage"], r["items_done"], r["items_total"], r["bytes_written"]) == (
        "rendering", 1, 2, 1234)
    assert r["progress_pct"] == 10 + 85 // 2
    assert "secret" not in json.dumps(r) and job_state.RUN_KEY not in r["filters"]
    old = rows[str(legacy.id)]
    assert old["filters"] is None and old["stage"] == "completed" and old["progress_pct"] == 100


async def test_demo_visitors_see_only_their_own_exports(
    app_fixture: FastAPI, store: Store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The public demo refuses POST /api/exports in its read-only
    middleware (main.py). Any export row stamped with a visitor id still
    stays with that visitor on every read path."""
    monkeypatch.setattr(get_settings(), "demo_mode", True)
    rid, uid = uuid.uuid4(), uuid.uuid4()
    a = {DEMO_SESSION_COOKIE: "a" * 32}
    b = {DEMO_SESSION_COOKIE: "b" * 32}
    mine = _job(rid, status="completed", run={"stage": "completed", "demo_session_id": "a" * 32})
    seeded = _job(rid, status="completed", run={"stage": "completed"})
    store.rows[ExportJob] += [mine, seeded]
    async with _client(app_fixture, store, record_id=rid, user_id=uid, cookies=b) as c:
        assert [r["id"] for r in (await c.get("/api/exports")).json()] == [str(seeded.id)]
        assert (await c.get(f"/api/exports/{mine.id}")).status_code == 404
        d = await c.get(f"/api/exports/{mine.id}/download", params={"file_type": "txt"})
        assert d.status_code == 404
    async with _client(app_fixture, store, record_id=rid, user_id=uid, cookies=a) as c:
        ids = {r["id"] for r in (await c.get("/api/exports")).json()}
        assert ids == {str(mine.id), str(seeded.id)}
        assert (await c.get(f"/api/exports/{mine.id}")).status_code == 200


async def test_demo_in_flight_cap_counts_only_this_visitor(store: Store) -> None:
    from starlette.requests import Request

    rid = uuid.uuid4()
    store.rows[ExportJob] += [
        _job(rid, run={"demo_session_id": "a" * 32}),
        _job(rid, run={"demo_session_id": "a" * 32}),
    ]
    settings = get_settings()

    def _req(cookie: str) -> Request:
        return Request({"type": "http", "headers": [
            (b"cookie", f"{DEMO_SESSION_COOKIE}={cookie}".encode())]})

    original = settings.demo_mode
    settings.demo_mode = True
    try:
        db: Any = FakeSession(store)
        assert await exports_route._in_flight_count(db, rid, _req("a" * 32)) == 2
        assert await exports_route._in_flight_count(db, rid, _req("b" * 32)) == 0
    finally:
        settings.demo_mode = original


# ---------------------------------------------------------------------------
# Re-auth for non-owners (ownchart#128)


def _queue_only(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _enqueue(job_id: str) -> str:
        return "arq-1"

    monkeypatch.setattr(exports_route, "enqueue_export", _enqueue)


async def test_caregiver_export_needs_password(
    app_fixture: FastAPI, store: Store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _queue_only(monkeypatch)
    async with _client(app_fixture, store, record_id=uuid.uuid4(), role="caregiver") as c:
        r = await c.post("/api/exports", json={"requested_format": "all"})
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["code"] == "password_required"
        r = await c.post("/api/exports", json={"current_password": ""})
        assert r.json()["detail"]["code"] == "password_required"
    assert store.jobs() == [] and store.audits() == []


async def test_caregiver_export_wrong_password_refused(
    app_fixture: FastAPI, store: Store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _queue_only(monkeypatch)
    secret = "wrong-SENTINEL-pw"  # noqa: S105 - test value
    async with _client(app_fixture, store, record_id=uuid.uuid4(), role="caregiver") as c:
        # The synthetic user's stored hash is not an argon2 hash; that is
        # a mismatch, not a 500.
        r = await c.post("/api/exports", json={"current_password": secret})
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "invalid_current_password"
    assert secret not in r.text
    assert store.jobs() == []


async def test_caregiver_export_right_password_creates_job(
    app_fixture: FastAPI, store: Store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _queue_only(monkeypatch)
    seen: list[str] = []

    def _verify(plain: str, _hashed: str) -> bool:
        seen.append(plain)
        return plain == "right-pw"

    monkeypatch.setattr(exports_route, "verify_password", _verify)
    rid = uuid.uuid4()
    async with _client(app_fixture, store, record_id=rid, role="caregiver") as c:
        r = await c.post("/api/exports", json={"current_password": "right-pw"})
    assert r.status_code == 201, r.text
    assert seen == ["right-pw"]
    [job] = store.jobs()
    assert job.person_record_id == rid
    # The password is never stored with the job or in its audit event.
    assert "right-pw" not in json.dumps(job.filters, default=str)
    assert all("right-pw" not in json.dumps(a.detail, default=str) for a in store.audits())


async def test_owner_export_skips_password_check(
    app_fixture: FastAPI, store: Store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _queue_only(monkeypatch)

    def _never(*_a: Any) -> bool:
        raise AssertionError("owners are not asked for a password")

    monkeypatch.setattr(exports_route, "verify_password", _never)
    async with _client(app_fixture, store, record_id=uuid.uuid4(), role="owner") as c:
        r = await c.post("/api/exports", json={})
    assert r.status_code == 201, r.text


async def test_caregiver_export_password_attempts_are_rate_limited(
    app_fixture: FastAPI, store: Store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _queue_only(monkeypatch)
    monkeypatch.setattr(get_settings(), "rate_limit_auth_max_attempts", 2)
    uid = uuid.uuid4()
    async with _client(
        app_fixture, store, record_id=uuid.uuid4(), role="caregiver", user_id=uid,
    ) as c:
        codes = [
            (await c.post("/api/exports", json={"current_password": "nope"})).status_code
            for _ in range(3)
        ]
    assert codes == [403, 403, 429]
