"""ownchart#49: config single source (P1-2), Redis job durability (P1-6),
sensitive material in errors and deletion (P1-13).

No Postgres or Redis needed: sessions and the arq pool are fakes that
record what the code asks for. Release review: sol_20260720_selfhosted_hosted_review.md.
"""

from __future__ import annotations

import ast
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from pydantic import SecretStr

from ownchart.core import account_deletion as ad
from ownchart.core import app_config as app_config_mod
from ownchart.core import config as config_mod
from ownchart.core import deletion_ledger
from ownchart.core.app_config import AppConfig, load_app_config, unknown_keys
from ownchart.core.config import (
    FILE_OVERLAY,
    ConfigError,
    Settings,
    production_problems,
    resolve_settings,
)
from ownchart.core.error_sanitize import safe_error_summary, scrub_text, scrubbed_error
from ownchart.core.rate_limit import counter_key
from ownchart.models.conversation import Conversation, ConversationMessage
from ownchart.models.export_job import ExportJob
from ownchart.models.extraction_job import ExtractionJob
from ownchart.models.sensemaking_job import SensemakingJob
from ownchart.models.source_document import SourceDocument
from ownchart.workers import (
    deletion_ledger_job,
    export_job,
    job_recovery,
    pdf_render_job,
    vision_extract_job,
)

API_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
INFRA = REPO_ROOT / "infra"
_IN_REPO = (INFRA / "docker-compose.yml").is_file()

SECRET = "s" * 48  # a long-enough synthetic session secret
DEK = "d" * 44
REAL_URL = "https://chart.test-instance.net"


# ===========================================================================
# P1-2 — configuration


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """Strip every OWNCHART_* variable, point config.yaml at tmp, and clear
    the settings caches before and after."""
    for key in list(os.environ):
        if key.startswith("OWNCHART_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)  # no stray .env
    cfg = tmp_path / "config.yaml"
    monkeypatch.setenv("OWNCHART_CONFIG_PATH", str(cfg))
    config_mod.get_settings.cache_clear()
    app_config_mod.get_app_config.cache_clear()
    yield cfg
    config_mod.get_settings.cache_clear()
    app_config_mod.get_app_config.cache_clear()


def _prod_env(monkeypatch: pytest.MonkeyPatch, **extra: str) -> None:
    monkeypatch.setenv("OWNCHART_ENV", "prod")
    monkeypatch.setenv("OWNCHART_SESSION_SECRET", SECRET)
    monkeypatch.setenv("OWNCHART_TOKEN_DEK", DEK)
    monkeypatch.setenv("OWNCHART_PUBLIC_BASE_URL", REAL_URL)
    for k, v in extra.items():
        monkeypatch.setenv(k, v)


def _yaml(path: Path, data: dict[str, Any]) -> None:
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def test_env_beats_yaml_beats_default() -> None:
    file_cfg = AppConfig.model_validate({
        "instance": {"public_base_url": "https://from-yaml.test-instance.net"},
        "llm": {"default_model": "yaml-model"},
        "auth": {"session_max_age_days": 3},
    })
    env = Settings(anthropic_default_model="env-model")
    resolved, sources, conflicts = resolve_settings(env, file_cfg)
    assert resolved.anthropic_default_model == "env-model"
    assert sources["llm.default_model"] == "env"
    assert conflicts == ["llm.default_model"]
    assert resolved.public_base_url == "https://from-yaml.test-instance.net"
    assert sources["instance.public_base_url"] == "config.yaml"
    assert resolved.session_max_age_seconds == 3 * 86400
    assert sources["auth.session_cookie_name"] == "default"


def test_env_equal_to_the_default_counts_as_unset() -> None:
    # Compose passes ${OWNCHART_PUBLIC_BASE_URL:-http://localhost:8080};
    # that fallback must not hide the config.yaml value.
    file_cfg = AppConfig.model_validate(
        {"instance": {"public_base_url": "https://from-yaml.test-instance.net"}},
    )
    env = Settings(public_base_url="http://localhost:8080")
    resolved, sources, _ = resolve_settings(env, file_cfg)
    assert resolved.public_base_url == "https://from-yaml.test-instance.net"
    assert sources["instance.public_base_url"] == "config.yaml"


@pytest.mark.parametrize(("path", "field", "yaml_value", "expected"), [
    ("instance.public_base_url", "public_base_url", "https://x.test-instance.net",
     "https://x.test-instance.net"),
    ("auth.session_cookie_name", "session_cookie_name", "oc_s", "oc_s"),
    ("auth.session_max_age_days", "session_max_age_seconds", 2, 2 * 86400),
    ("llm.default_model", "anthropic_default_model", "m-default", "m-default"),
    ("llm.vision_model", "anthropic_vision_model", "m-vision", "m-vision"),
    ("privacy.debug_payloads_default", "debug_payloads", True, True),
])
def test_every_overlapping_yaml_key_changes_runtime_settings(
    clean_env: Path, path: str, field: str, yaml_value: Any, expected: Any,
) -> None:
    section, key = path.split(".")
    _yaml(clean_env, {section: {key: yaml_value}})
    settings = config_mod.get_settings()
    assert getattr(settings, field) == expected
    # get_app_config reports the same effective value.
    cfg = app_config_mod.get_app_config()
    if field == "session_max_age_seconds":
        assert cfg.auth.session_max_age_days == yaml_value
    else:
        assert getattr(getattr(cfg, section), key) == expected


def test_overlay_table_covers_every_parametrized_key() -> None:
    assert {p for p, _f, _c in FILE_OVERLAY} == {
        "instance.public_base_url", "auth.session_cookie_name",
        "auth.session_max_age_days", "llm.default_model", "llm.vision_model",
        "privacy.debug_payloads_default",
    }


def _leaf_paths(model: type[Any], prefix: str = "") -> list[str]:
    out: list[str] = []
    for name, field in model.model_fields.items():
        ann = field.annotation
        if isinstance(ann, type) and hasattr(ann, "model_fields"):
            out += _leaf_paths(ann, f"{prefix}{name}.")
        else:
            out.append(f"{prefix}{name}")
    return out


def test_every_config_key_has_a_runtime_consumer() -> None:
    """A key nobody reads looks configured and does nothing (the review's
    "documented controls are dead")."""
    overlay = {p for p, _f, _c in FILE_OVERLAY}
    source = "\n".join(
        p.read_text(encoding="utf-8")
        for p in (API_ROOT).rglob("*.py")
        if "tests" not in p.parts and p.name != "app_config.py"
    )
    dead = []
    for path in _leaf_paths(AppConfig):
        if path in overlay:
            continue
        section, key = path.split(".", 1)
        if f".{section}.{key}" not in source and f"{section}.{key}" not in source:
            dead.append(path)
    assert dead == [], f"config keys with no consumer: {dead}"


def test_example_config_has_only_known_keys() -> None:
    if not _IN_REPO:
        pytest.skip("infra/ only in a repo checkout")
    raw = yaml.safe_load((INFRA / "config.example.yaml").read_text())
    assert unknown_keys(raw) == []
    AppConfig.model_validate(raw)


def test_unknown_and_removed_keys_are_named(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    _yaml(p, {"ingest": {"vision_extraction_enabled": False}, "retention": {"x": 1},
              "auth": {"allow_self_registration": True}})
    cfg, notes = load_app_config(strict=True, path=p)
    assert cfg.auth.allow_self_registration is True
    assert any("ingest.vision_extraction_enabled" in n and "retention" in n for n in notes)


def test_malformed_yaml_falls_back_in_dev_and_fails_in_prod(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_text("auth: [unclosed\n  patient: Jane Doe 1980-01-01", encoding="utf-8")
    cfg, notes = load_app_config(strict=False, path=p)
    assert cfg == AppConfig()
    assert notes and "not valid" in notes[0]
    # The note names the error class only, never the file's content.
    assert "Jane" not in notes[0] and "1980" not in notes[0]
    with pytest.raises(ConfigError) as exc:
        load_app_config(strict=True, path=p)
    assert "Jane" not in str(exc.value)


def test_invalid_types_fail_in_prod(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    _yaml(p, {"auth": {"session_max_age_days": "forever"}})
    with pytest.raises(ConfigError):
        load_app_config(strict=True, path=p)


def test_prod_with_valid_config_starts(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prod_env(monkeypatch)
    s = config_mod.get_settings()
    assert s.env == "prod" and s.public_base_url == REAL_URL
    report = config_mod.effective_config_report()
    assert report["secrets_set"]["session_secret"] is True
    # Secret-free: no secret value anywhere in the report.
    dumped = json.dumps(report, default=str)
    assert SECRET not in dumped and DEK not in dumped


@pytest.mark.parametrize(("env_overrides", "yaml_data", "needle"), [
    ({"OWNCHART_SESSION_SECRET": "change-me-in-env"}, None, "SESSION_SECRET"),
    ({"OWNCHART_SESSION_SECRET": "short"}, None, "SESSION_SECRET"),
    ({"OWNCHART_TOKEN_DEK": ""}, None, "TOKEN_DEK"),
    ({"OWNCHART_DEBUG_PAYLOADS": "true"}, None, "debug payload"),
    ({}, {"privacy": {"debug_payloads_default": True}}, "debug payload"),
    ({"OWNCHART_PUBLIC_BASE_URL": "https://your-instance.example.com"}, None, "example host"),
    ({}, {"instance": {"public_base_url": "https://other.test-instance.net"}}, "differs"),
    ({}, "not: [valid", "not valid"),
])
def test_prod_fails_closed(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch,
    env_overrides: dict[str, str], yaml_data: Any, needle: str,
) -> None:
    _prod_env(monkeypatch, **env_overrides)
    if isinstance(yaml_data, dict):
        _yaml(clean_env, yaml_data)
    elif isinstance(yaml_data, str):
        clean_env.write_text(yaml_data, encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        config_mod.get_settings()
    assert needle in str(exc.value)
    assert SECRET not in str(exc.value)


def test_placeholder_yaml_url_under_a_real_env_url_is_a_note_not_a_failure(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The review's finding: production config.yaml kept the example URL
    # while the environment carried the real one.
    _prod_env(monkeypatch)
    _yaml(clean_env, {"instance": {"public_base_url": "https://your-instance.example.com"}})
    s = config_mod.get_settings()
    assert s.public_base_url == REAL_URL
    report = config_mod.effective_config_report()
    assert report["conflicts"] == ["instance.public_base_url"]
    assert any("environment wins" in n for n in report["notes"])


@pytest.mark.parametrize("yaml_url", [
    REAL_URL + "/", REAL_URL.upper().replace("HTTPS", "https"), REAL_URL.replace("chart", "CHART"),
])
def test_same_public_url_spelled_differently_is_not_a_conflict(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, yaml_url: str,
) -> None:
    _prod_env(monkeypatch)
    _yaml(clean_env, {"instance": {"public_base_url": yaml_url}})
    assert config_mod.get_settings().public_base_url == REAL_URL
    assert config_mod.effective_config_report()["conflicts"] == []


def test_dev_tolerates_what_prod_refuses(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OWNCHART_DEBUG_PAYLOADS", "true")
    clean_env.write_text("not: [valid", encoding="utf-8")
    s = config_mod.get_settings()
    assert s.env == "dev" and s.debug_payloads is True


def test_production_alias_normalizes() -> None:
    assert Settings(env="Production").env == "prod"


def test_production_problems_is_secret_free() -> None:
    s = Settings(env="prod", session_secret=SecretStr("x"), public_base_url="ftp://nope")
    problems = production_problems(s, AppConfig(), [])
    assert any("SESSION_SECRET" in p for p in problems)
    assert any("not an http(s) URL" in p for p in problems)
    assert all("x" != p for p in problems)


@pytest.mark.skipif(not _IN_REPO, reason="compose files only in a repo checkout")
@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.demo.yml"])
def test_worker_resolves_the_same_environment_as_the_api(name: str) -> None:
    services = yaml.safe_load((INFRA / name).read_text())["services"]
    api_env = dict(services["api"]["environment"])
    # The first-owner setup token is a credential only the api checks.
    api_env.pop("OWNCHART_SETUP_TOKEN", None)
    assert services["worker"]["environment"] == api_env
    assert "OWNCHART_SETUP_TOKEN" not in services["worker"]["environment"]
    # Both read the same config.yaml.
    assert any("config.yaml" in v for v in services["worker"]["volumes"])


# ===========================================================================
# P1-6 — Redis persistence and DB-ledger recovery


@pytest.mark.skipif(not _IN_REPO, reason="compose files only in a repo checkout")
@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.demo.yml"])
def test_redis_keeps_an_append_only_file_on_a_volume(name: str) -> None:
    data = yaml.safe_load((INFRA / name).read_text())
    redis = data["services"]["redis"]
    cmd = redis["command"]
    assert cmd[cmd.index("--appendonly") + 1] == "yes"
    assert cmd[cmd.index("--appendfsync") + 1] == "everysec"
    assert cmd[cmd.index("--dir") + 1] == "/data"
    vol = redis["volumes"][0].split(":")
    assert vol[1] == "/data" and vol[0] in data["volumes"]
    # Still internal-only.
    assert redis["networks"] == ["data"] and not redis.get("ports")


def test_rate_limit_keys_hold_no_email_or_ip() -> None:
    key = counter_key("login", "email:patient@clinic.test", 905.0, 300)
    assert "patient" not in key and "@" not in key
    assert key == counter_key("login", "email:patient@clinic.test", 1100.0, 300)
    assert key != counter_key("login", "email:other@clinic.test", 905.0, 300)
    assert "1.2.3.4" not in counter_key("login", "ip:1.2.3.4", 905.0, 300)


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Rows:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class LedgerDb:
    """Fake session over in-memory rows. Applies the in-flight filter each
    recovery query states, so tests see what Postgres would return."""

    def __init__(self) -> None:
        self.rows: dict[type, list[Any]] = {}
        self.added: list[Any] = []
        self.commits = 0

    def put(self, *objs: Any) -> None:
        for o in objs:
            self.rows.setdefault(type(o), []).append(o)

    async def execute(self, stmt: Any) -> _Rows:
        entity = stmt.column_descriptions[0]["entity"]
        rows = list(self.rows.get(entity, []))
        sql = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        if f"{entity.__tablename__}.id = " in sql:
            rows = [r for r in rows if str(r.id) in sql or r.id.hex in sql]
        if entity is SourceDocument:
            def meta(r: SourceDocument) -> dict[str, Any]:
                return r.raw_metadata or {}
            if "processing_status" in sql:
                rows = [r for r in rows
                        if meta(r).get("processing_status") in ("pending", "running")]
            elif "vision_queued_at" in sql:
                rows = [r for r in rows
                        if r.source_type == "photo" and "vision_queued_at" in meta(r)]
            elif "pdf_render_status" in sql:
                rows = [r for r in rows
                        if meta(r).get("pdf_render_status") in ("pending", "rendering")]
        elif entity in (ExtractionJob, ExportJob, SensemakingJob):
            rows = [r for r in rows if r.status in ("pending", "running")]
        elif entity is Conversation:
            replied = {m.conversation_id for m in self.added if isinstance(m, ConversationMessage)
                       and m.role == "assistant"}
            rows = [r for r in rows if (r.scope or {}).get("status") == "running"
                    and r.id not in replied]
        return _Rows(rows)

    async def get(self, model: Any, key: Any, **_kw: Any) -> Any:
        for r in self.rows.get(model, []):
            if r.id == key:
                return r
        return None

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None


def _install(monkeypatch: pytest.MonkeyPatch, db: LedgerDb) -> None:
    @asynccontextmanager
    async def _session() -> AsyncIterator[LedgerDb]:
        yield db

    for mod in (job_recovery, pdf_render_job, export_job, vision_extract_job):
        monkeypatch.setattr(mod, "SessionLocal", _session)


class FakeArq:
    """arq pool stand-in: a queue of (function, args) that can be wiped."""

    def __init__(self) -> None:
        self.queue: list[SimpleNamespace] = []
        self.enqueued: list[tuple[str, str]] = []
        self.unreadable = False

    async def enqueue_job(self, function: str, *args: Any, **_kw: Any) -> SimpleNamespace:
        job = SimpleNamespace(function=function, args=args, job_id=uuid.uuid4().hex)
        self.queue.append(job)
        self.enqueued.append((function, str(args[0])))
        return job

    async def queued_jobs(self) -> list[SimpleNamespace]:
        if self.unreadable:
            raise ConnectionError("redis down")
        return list(self.queue)

    def wipe(self) -> None:
        self.queue.clear()


def _meta(src: SourceDocument) -> dict[str, Any]:
    return dict(src.raw_metadata or {})


NOW = datetime.now(UTC)
OLD = NOW - timedelta(hours=6)


def _extraction(status: str, *, started: datetime | None = None, error: str | None = None,
                created: datetime = OLD) -> ExtractionJob:
    return ExtractionJob(
        id=uuid.uuid4(), source_document_id=uuid.uuid4(), person_record_id=uuid.uuid4(),
        user_id=uuid.uuid4(), status=status, started_at=started, error=error,
        created_at=created, completed_pages=0, page_errors=[],
    )


def _source(**meta: Any) -> SourceDocument:
    stype = meta.pop("source_type", "fhir_bundle")
    return SourceDocument(
        id=uuid.uuid4(), owner_user_id=uuid.uuid4(), person_record_id=uuid.uuid4(),
        source_type=stype, storage_uri="/data/evidence/x", hash="h",
        mime_type="application/octet-stream", acquired_at=OLD, created_at=OLD,
        raw_metadata=meta,
    )


@pytest.mark.parametrize(("status", "kw", "at_startup", "alive", "expected"), [
    ("pending", {}, False, True, "skip"),
    ("pending", {}, True, True, "skip"),
    ("pending", {}, True, False, "requeue"),
    ("pending", {"created": NOW}, False, False, "skip"),
    ("pending", {}, False, False, "requeue"),
    ("running", {"started": NOW}, False, False, "skip"),
    ("running", {"started": NOW}, True, False, "restart"),
    ("running", {"started": OLD}, False, False, "restart"),
    ("running", {"started": OLD, "error": "WorkerInterrupted x2"}, True, False, "abandon"),
])
def test_plan_extraction(status: str, kw: dict[str, Any], at_startup: bool, alive: bool,
                         expected: str) -> None:
    job = _extraction(status, **kw)
    action = job_recovery.plan_extraction(job, now=NOW, at_startup=at_startup, alive=alive)
    assert action == expected


async def test_redis_wipe_recovers_every_lane_from_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chaos: the queue is gone while rows are pending/running in every
    lane. The startup recovery requeues or closes each from Postgres, and
    a second pass with the requeued jobs present adds nothing."""
    db = LedgerDb()
    ext_pending = _extraction("pending")
    ext_running = _extraction("running", started=NOW - timedelta(minutes=5))
    push_pending = _source(processing_status="pending")
    push_running = _source(processing_status="running", processing_started_at=OLD.isoformat())
    photo = _source(source_type="photo", vision_queued_at=OLD.isoformat(), vision_pending=True)
    pdf_pending = _source(source_type="pdf", pdf_render_status="pending")
    pdf_rendering = _source(source_type="pdf", pdf_render_status="rendering",
                            pdf_render_attempts=1, pdf_render_started_at=OLD.isoformat())
    export_pending = ExportJob(id=uuid.uuid4(), person_record_id=uuid.uuid4(), user_id=uuid.uuid4(),
                               requested_at=OLD, requested_format="json", status="pending",
                               filters={})
    sm_job = SensemakingJob(id=uuid.uuid4(), user_id=uuid.uuid4(), job_type="episode_intelligence",
                            status="running", privacy_mode="full_source", scope={},
                            created_at=OLD)
    conv = Conversation(id=uuid.uuid4(), user_id=uuid.uuid4(), person_record_id=uuid.uuid4(),
                        kind="episode_intelligence", scope={"status": "running"}, created_at=OLD)
    db.put(ext_pending, ext_running, push_pending, push_running, photo,
           pdf_pending, pdf_rendering, export_pending, sm_job, conv)
    _install(monkeypatch, db)
    pool = FakeArq()
    ctx = {"redis": pool}

    pool.wipe()
    await job_recovery.recover_all(ctx, at_startup=True)
    await pdf_render_job.recover_pdf_renders(ctx, at_startup=True)
    await export_job.recover_exports(ctx, at_startup=True)

    requeued = set(pool.enqueued)
    assert ("extract_pages_task", str(ext_pending.id)) in requeued
    assert ("extract_pages_task", str(ext_running.id)) in requeued
    assert ext_running.status == "pending" and ext_running.error == "WorkerInterrupted x1"
    assert ("process_auto_export_push", str(push_pending.id)) in requeued
    assert ("process_personal_photo", str(photo.id)) in requeued
    assert _meta(photo)["vision_attempts"] == 1
    assert ("render_pdf_source", str(pdf_pending.id)) in requeued
    assert ("render_pdf_source", str(pdf_rendering.id)) in requeued
    assert ("run_export", str(export_pending.id)) in requeued
    # Not re-run: closed with fixed codes.
    assert _meta(push_running)["processing_status"] == "failed"
    assert _meta(push_running)["processing_error"] == "ProcessingInterrupted"
    assert sm_job.status == "failed" and "interrupted" in (sm_job.error or "")
    assert conv.scope["status"] == "failed"
    assert any(isinstance(m, ConversationMessage) and m.conversation_id == conv.id
               for m in db.added)

    # Idempotent: a periodic sweep with the requeued jobs still queued
    # adds no copies for the lanes that check the queue.
    before = len(pool.enqueued)
    await job_recovery.recover_all(ctx, at_startup=False)
    assert len(pool.enqueued) == before


async def test_unreadable_queue_requeues_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    db = LedgerDb()
    db.put(_extraction("pending"), _source(processing_status="pending"))
    _install(monkeypatch, db)
    pool = FakeArq()
    pool.unreadable = True
    await job_recovery.recover_all({"redis": pool}, at_startup=False)
    assert pool.enqueued == []


async def test_poison_extraction_is_abandoned_not_looped(monkeypatch: pytest.MonkeyPatch) -> None:
    db = LedgerDb()
    job = _extraction("running", started=OLD)
    db.put(job)
    _install(monkeypatch, db)
    pool = FakeArq()
    for expected in ("WorkerInterrupted x1", "WorkerInterrupted x2"):
        await job_recovery.recover_extraction_jobs({"redis": pool}, at_startup=True)
        assert job.error == expected
        job.status = "running"  # the requeued run starts and kills the worker again
        pool.wipe()
    await job_recovery.recover_extraction_jobs({"redis": pool}, at_startup=True)
    assert job.status == "failed" and job.error == "ExtractionAbandoned"
    assert len(pool.enqueued) == 2


async def test_poison_photo_is_abandoned(monkeypatch: pytest.MonkeyPatch) -> None:
    db = LedgerDb()
    photo = _source(source_type="photo", vision_queued_at=OLD.isoformat(), vision_attempts=3,
                    vision_pending=True)
    db.put(photo)
    _install(monkeypatch, db)
    pool = FakeArq()
    await job_recovery.recover_photo_vision({"redis": pool}, at_startup=True)
    assert pool.enqueued == []
    assert _meta(photo)["vision_failed"] == "VisionAbandoned"
    assert _meta(photo)["vision_pending"] is False
    assert "vision_queued_at" not in _meta(photo)


async def test_duplicate_extraction_delivery_does_no_work(monkeypatch: pytest.MonkeyPatch) -> None:
    """A second copy (recovery requeue + arq's own retry) finds the row
    claimed by another run and returns before touching pages."""
    db = LedgerDb()
    job = _extraction("running", started=NOW)
    job.arq_job_id = "owner-run"
    db.put(job)
    _install(monkeypatch, db)
    out = await vision_extract_job.extract_pages_task({"job_id": "other-run"}, str(job.id))
    assert out == {"status": "superseded"}
    assert job.arq_job_id == "owner-run" and job.status == "running"


async def test_duplicate_auto_export_delivery_does_no_work(monkeypatch: pytest.MonkeyPatch) -> None:
    from ownchart.workers import auto_export_job
    db = LedgerDb()
    src = _source(processing_status="running", processing_started_at=NOW.isoformat())
    db.put(src)

    @asynccontextmanager
    async def _session() -> AsyncIterator[LedgerDb]:
        yield db

    monkeypatch.setattr(auto_export_job, "SessionLocal", _session)
    out = await auto_export_job.process_auto_export_push({}, str(src.id))
    assert out == {"status": "running"}
    assert _meta(src)["processing_status"] == "running"


async def test_photo_vision_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing owed → no LLM call; another live run → superseded."""
    db = LedgerDb()
    done = _source(source_type="photo", vision={"description": "x"})
    busy = _source(source_type="photo", vision_queued_at=NOW.isoformat(),
                   vision_run_id="owner", vision_started_at=NOW.isoformat())
    db.put(done, busy)
    _install(monkeypatch, db)
    out = await vision_extract_job.process_personal_photo({"job_id": "dup"}, str(done.id))
    assert out == {"status": "skipped", "reason": "nothing owed"}
    out = await vision_extract_job.process_personal_photo({"job_id": "dup"}, str(busy.id))
    assert out == {"status": "superseded"}
    assert _meta(busy)["vision_run_id"] == "owner"


def test_photo_recovery_leaves_a_live_run_alone() -> None:
    meta = {"vision_queued_at": OLD.isoformat(), "vision_run_id": "r",
            "vision_started_at": (NOW - timedelta(minutes=20)).isoformat()}
    assert job_recovery.plan_photo_vision(meta, now=NOW, at_startup=False) == "skip"
    assert job_recovery.plan_photo_vision(meta, now=NOW, at_startup=True) == "requeue"


def test_arq_keeps_no_results_and_photo_has_one_try() -> None:
    ws = vision_extract_job.WorkerSettings
    # Results would pickle exception text into the append-only file.
    assert ws.keep_result == 0
    photo = [f for f in ws.functions if getattr(f, "name", "") == "process_personal_photo"]
    assert photo and photo[0].max_tries == 1


def test_rate_limit_key_is_keyed_by_the_session_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    from ownchart.core import rate_limit
    a = counter_key("login", "ip:1.2.3.4", 905.0, 300)
    monkeypatch.setattr(rate_limit, "get_settings",
                        lambda: SimpleNamespace(session_secret=SecretStr("another-secret-value")))
    assert counter_key("login", "ip:1.2.3.4", 905.0, 300) != a


def test_worker_registers_the_sweeps() -> None:
    crons = vision_extract_job.WorkerSettings.cron_jobs
    names = {getattr(c.coroutine, "__name__", "") for c in crons}
    assert {"sweep_stranded_jobs_cron", "retry_deletion_ledger_cron",
            "sweep_stale_pdf_renders_cron", "sweep_stale_exports_cron"} <= names


# ===========================================================================
# P1-13 — error text and deletion


class _HttpError(Exception):
    def __init__(self, msg: str, status_code: int) -> None:
        super().__init__(msg)
        self.status_code = status_code


@pytest.mark.parametrize("message", [
    "patient jane.doe@clinic.test DOB 1980-01-31 MRN 00123456789",
    "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJlLXZhbHVl",
    "GET https://fhir.test/Patient?code=SECRETCODE&state=abc failed",
    "(psycopg) INSERT INTO extracted_facts ... [parameters: ('Metformin 500mg', 'Jane Doe')]",
    "Could not parse line: 'Diagnosis: Type 2 diabetes, Jane Doe'",
])
def test_safe_error_summary_carries_no_message_text(message: str) -> None:
    out = safe_error_summary(_HttpError(message, 401))
    assert out.startswith("_HttpError http_401")
    for fragment in ("jane", "Jane", "1980", "SECRETCODE", "eyJ", "Metformin", "diabetes",
                     "00123456789", "https://"):
        assert fragment not in out


def test_safe_error_summary_code_and_hint() -> None:
    assert safe_error_summary(TimeoutError("read timed out"), code="sync_failed") == \
        "sync_failed: TimeoutError timeout"
    assert safe_error_summary(RuntimeError("google_refresh_revoked")) == "RuntimeError revoked"
    assert safe_error_summary(RuntimeError("44 of 45 requests got HTTP 401")) == \
        "RuntimeError http_401"


def test_scrub_text_for_logs() -> None:
    raw = ("user jane.doe@clinic.test token=abc123secret Bearer abcdefghijklmnop "
           "url https://h.test/cb?code=XYZ&state=1 dob 01/31/1980 mrn 123456789 "
           "[parameters: ('Jane Doe',)]")
    out = scrub_text(raw)
    for fragment in ("jane.doe", "abc123secret", "abcdefghijklmnop", "code=XYZ", "01/31/1980",
                     "123456789", "Jane Doe"):
        assert fragment not in out
    assert "https://h.test/cb" in out
    assert len(scrub_text("x" * 5000)) <= 301
    assert scrubbed_error(ValueError("mail jane@clinic.test")).startswith("ValueError: mail ")


def test_logger_scrubs_error_values_and_redacts_filenames() -> None:
    from ownchart.core import logger
    out = logger._walk({
        "error": "failed for jane.doe@clinic.test token=zzz-secret-zzz",
        "original_filename": "Jane Doe biopsy.pdf",
        "nested": {"filename": "x.pdf", "detail": "Bearer abcdefghijklmnopqrst"},
        "count": 3,
    })
    assert "jane.doe" not in out["error"] and "zzz-secret-zzz" not in out["error"]
    assert out["original_filename"] == "[REDACTED-PHI]"
    assert out["nested"]["filename"] == "[REDACTED-PHI]"
    assert "abcdefghijklmnopqrst" not in out["nested"]["detail"]
    assert out["count"] == 3


_ERROR_SINKS = {"error", "last_error", "error_message", "processing_error", "extraction_error"}


def _exception_text(node: ast.AST, exc_names: set[str]) -> bool:
    """True when ``node`` stringifies an exception variable."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) \
                and sub.func.id in ("str", "repr") and sub.args \
                and isinstance(sub.args[0], ast.Name) and sub.args[0].id in exc_names:
            return True
        if isinstance(sub, ast.FormattedValue) and isinstance(sub.value, ast.Name) \
                and sub.value.id in exc_names:
            return True
    return False


def test_no_exception_text_is_stored_in_error_columns() -> None:
    """Static ratchet: no ``x.error = str(e)`` / ``meta["processing_error"] =
    f"...{e}"`` / ``last_error=str(e)`` anywhere in the api package."""
    offenders: list[str] = []
    for path in API_ROOT.rglob("*.py"):
        if "tests" in path.parts or path.name == "error_sanitize.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for handler in ast.walk(tree):
            if not isinstance(handler, ast.ExceptHandler) or not handler.name:
                continue
            names = {handler.name}
            for node in ast.walk(handler):
                values: list[ast.AST] = []
                if isinstance(node, ast.Assign):
                    for t in node.targets:
                        if isinstance(t, ast.Attribute) and t.attr in _ERROR_SINKS:
                            values.append(node.value)
                        if isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) \
                                and t.slice.value in _ERROR_SINKS:
                            values.append(node.value)
                if isinstance(node, ast.Call):
                    fn = node.func
                    is_log = isinstance(fn, ast.Attribute) and fn.attr in (
                        "warning", "info", "error", "debug", "exception")
                    for kw in node.keywords:
                        if kw.arg in _ERROR_SINKS - {"error"} or (
                            kw.arg == "error" and not is_log
                            and not (isinstance(fn, ast.Name) and fn.id == "print")
                        ):
                            values.append(kw.value)
                if isinstance(node, ast.Dict):
                    for dk, dv in zip(node.keys, node.values, strict=True):
                        if isinstance(dk, ast.Constant) and dk.value in _ERROR_SINKS:
                            values.append(dv)
                line = getattr(node, "lineno", 0)
                for value in values:
                    if _exception_text(value, names):
                        offenders.append(f"{path.relative_to(API_ROOT)}:{line}")
    assert sorted(set(offenders)) == [], offenders


# --- deletion ---------------------------------------------------------------


class _Res:
    def __init__(self, rows: list[Any] | None = None, rowcount: int | None = None) -> None:
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def scalars(self) -> _Res:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _SeqSession:
    def __init__(self, results: list[_Res]) -> None:
        self._results = list(results)
        self.commits = 0

    async def execute(self, *a: Any, **k: Any) -> _Res:
        return self._results.pop(0)

    def add(self, obj: Any) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1


def _vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = SimpleNamespace(data_dir=tmp_path)
    monkeypatch.setattr(ad, "get_settings", lambda: fake)
    monkeypatch.setattr(deletion_ledger, "get_settings", lambda: fake)
    monkeypatch.setattr(deletion_ledger_job, "get_settings", lambda: fake)


def _write(path: Path, data: bytes = b"phi") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


async def test_delete_account_ledger_purges_every_user_owned_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deletion ledger: blob, page renders, photo thumbnails and exports of
    the purged record, plus the user's export on a surviving record, are
    gone; a shared blob stays; a failed removal is retried by the worker
    until it is gone."""
    _vault(tmp_path, monkeypatch)
    uid, other = uuid.uuid4(), uuid.uuid4()
    rec_solo, rec_shared = uuid.uuid4(), uuid.uuid4()
    src_pdf, src_photo, src_shared = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    exp_solo, exp_on_shared = uuid.uuid4(), uuid.uuid4()

    blob_gone = _write(tmp_path / "evidence" / "aa" / "bb" / "aabb.pdf")
    blob_photo = _write(tmp_path / "evidence" / "cc" / "dd" / "ccdd.jpg")
    blob_shared = _write(tmp_path / "evidence" / "ee" / "ff" / "eeff.pdf")
    render_pdf = _write(tmp_path / "renders" / str(src_pdf) / "page-1.png")
    render_photo = _write(tmp_path / "renders" / str(src_photo) / "thumb-sm.webp")
    export_solo = _write(tmp_path / "exports" / str(exp_solo) / "record.json")
    export_shared = _write(tmp_path / "exports" / str(exp_on_shared) / "record.pdf")
    keep_other_user = _write(tmp_path / "exports" / str(uuid.uuid4()) / "theirs.pdf")

    # Make one directory removal fail once.
    real_remove = deletion_ledger._remove_one
    calls = {"n": 0}

    def flaky(path: Path) -> None:
        if path.name == str(exp_on_shared) and calls["n"] == 0:
            calls["n"] += 1
            raise PermissionError("busy")
        real_remove(path)

    monkeypatch.setattr(deletion_ledger, "_remove_one", flaky)

    session = _SeqSession([
        _Res(rows=[rec_solo, rec_shared]),                    # owner memberships
        _Res(rows=[rec_solo]),                                # created records
        _Res(rows=[(rec_solo, uid), (rec_shared, uid), (rec_shared, other)]),
        _Res(rows=[(rec_solo, uid), (rec_shared, other)]),    # created_by
        _Res(rows=[                                           # purged sources
            (src_pdf, "h-gone", str(blob_gone)),
            (src_photo, "h-photo", str(blob_photo)),
            (src_shared, "h-shared", str(blob_shared)),
        ]),
        _Res(rows=[exp_solo, exp_on_shared]),                 # export jobs
        _Res(rowcount=1),                                     # delete PersonRecord
        _Res(), _Res(), _Res(),                               # authored rows
        _Res(),                                               # delete User
        _Res(rows=["h-shared"]),                              # surviving hashes
    ])
    user = SimpleNamespace(id=uid)
    summary = await ad.delete_user_account(session, user)  # type: ignore[arg-type]

    for gone in (blob_gone, blob_photo, render_pdf.parent, render_photo.parent, export_solo.parent):
        assert not gone.exists(), gone
    assert blob_shared.exists() and keep_other_user.exists()
    assert summary["removed_blobs"] == 2
    assert summary["removed_render_dirs"] == 2
    assert summary["removed_export_dirs"] == 1
    assert summary["files_pending_retry"] == 1
    assert summary["files_verified_gone"] == 0
    entries = deletion_ledger.pending_entries(tmp_path)
    assert len(entries) == 1
    entry = json.loads(entries[0].read_text())
    assert entry["paths"] == [str(export_shared.parent)]
    # Ledger entries hold vault paths only.
    assert set(entry) == {"created_at", "reason", "paths"}

    stats = await deletion_ledger_job.retry_deletion_ledger_cron({"redis": object()})
    assert stats["ledger"]["cleared"] == 1
    assert not export_shared.parent.exists()
    assert deletion_ledger.pending_entries(tmp_path) == []
    assert session.commits == 1


def test_remove_paths_refuses_anything_outside_the_data_roots(tmp_path: Path) -> None:
    outsider = _write(tmp_path / "postgres" / "PG_VERSION")
    sneaky = tmp_path / "renders" / ".." / "postgres"
    res = deletion_ledger.remove_paths([str(outsider), str(sneaky)], data_dir=tmp_path)
    assert sorted(res.refused) == sorted([str(outsider), str(sneaky)])
    assert outsider.exists()


async def test_orphan_sweep_removes_dirs_whose_rows_are_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _vault(tmp_path, monkeypatch)
    live_src, dead_src, young_src = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    dead_export = uuid.uuid4()
    for sid in (live_src, dead_src, young_src):
        _write(tmp_path / "renders" / str(sid) / "page-1.png")
    _write(tmp_path / "exports" / str(dead_export) / "x.json")
    old = time.time() - 2 * 3600
    for d in (live_src, dead_src):
        os.utime(tmp_path / "renders" / str(d), (old, old))
    os.utime(tmp_path / "exports" / str(dead_export), (old, old))

    async def live_ids(model: Any, ids: list[uuid.UUID]) -> set[uuid.UUID]:
        return {live_src} if model is SourceDocument else set()

    monkeypatch.setattr(deletion_ledger_job, "_live_ids", live_ids)
    out = await deletion_ledger_job.sweep_orphan_dirs(tmp_path)
    assert out == {"orphans": 2, "removed": 2, "pending": 0}
    assert (tmp_path / "renders" / str(live_src)).exists()
    assert (tmp_path / "renders" / str(young_src)).exists()  # may be an upload in flight
    assert not (tmp_path / "renders" / str(dead_src)).exists()
    assert not (tmp_path / "exports" / str(dead_export)).exists()


def test_delete_account_still_takes_the_admin_mutation_lock() -> None:
    """#95: the self-delete path keeps its unconditional lock."""
    import inspect

    from ownchart.routes import account
    src = inspect.getsource(account.delete_account)
    assert "await serialize_admin_mutation(db)" in src
    assert src.index("serialize_admin_mutation") < src.index("delete_user_account(db, user)")
