"""Live-Postgres cross-record authorization matrix (ownchart#27, P1-1).

sol_20260720_selfhosted_hosted_review.md P1: "Add authorization-matrix tests
that attempt every cross-user, cross-record and future cross-tenant ID
substitution." The perimeter tests elsewhere check handler source or run
against a fake session; this file runs the real app against a real, migrated
Postgres, so every answer comes out of the real SQL.

The world (one scratch database per test):

  A  owner of record A          B  owner of record B
  C  viewer on record A         D  caregiver on record A
  E  revoked caregiver on A     X  instance admin, owner of record X

Records A and B each hold the same kinds of rows (sources, anchors, facts,
topics, briefs, conversations, events, calendar, connectors, exports,
model runs, sensemaking jobs and candidates, tokens, credentials, invites).
Every string in record A carries the marker ``ALPHA_MARK`` and every string
in record B ``BRAVO_MARK``. Neither marker can occur in a UUID, so a marker in
a response is a leak, not a coincidence. Both records hold a topic with the
slug ``knee`` and facts that match it, so slug lookups and topic matching
have to choose by record, not by name.

Checks:
  * every route that resolves an active record (found by walking the app's
    dependency tree, so a new route is covered the day it lands) refuses
    unauthenticated callers, revoked members, and B asking for record A by
    header, by session pin and by device token;
  * role gates: viewer C gets 403 on every caregiver/owner route, caregiver
    D on every owner route, non-admins on every admin route;
  * ID substitution: B, on B's own record, sends record A's ids to every
    route that takes one; each answer is 403/404 with no ALPHA marker, and
    a fingerprint of every record-A row is unchanged afterwards;
  * list and search routes for B return B's rows and none of A's;
  * an export B requests contains B's record and nothing of A's;
  * A6 regression: source sensemaking matches topics from the source's own
    record only (the model input is captured, not sent).

Isolation: each test clones the migrated database named in
OWNCHART_DATABASE_URL and drops the clone. The fixture refuses a template that
has users in it. Enabled only with OWNCHART_LIVE_PG_TESTS=1 and
OWNCHART_DATABASE_URL set (CI's alembic-check job). Skipped otherwise.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.routing import APIRoute
from sqlalchemy import event, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from ownchart.core.auth_context import HEADER_PERSON_RECORD, get_auth_context
from ownchart.core.config import get_settings
from ownchart.core.db import get_session
from ownchart.core.security import sign_session
from ownchart.models.auto_export_token import AutoExportToken
from ownchart.models.brief_message import BriefMessage
from ownchart.models.calendar_event import CalendarEvent
from ownchart.models.calendar_oauth_credential import CalendarOAuthCredential
from ownchart.models.calendar_source import CalendarSource
from ownchart.models.conversation import Conversation, ConversationMessage
from ownchart.models.device_token import DeviceToken
from ownchart.models.episode import Episode
from ownchart.models.evidence_anchor import EvidenceAnchor
from ownchart.models.export_file import ExportFile
from ownchart.models.export_job import ExportJob
from ownchart.models.extracted_fact import ExtractedFact
from ownchart.models.extraction_job import ExtractionJob
from ownchart.models.invitation import Invitation
from ownchart.models.llm_provider_credential import LlmProviderCredential
from ownchart.models.membership import Membership
from ownchart.models.model_run import ModelRun
from ownchart.models.person_record import PersonRecord
from ownchart.models.provider_connection import ProviderConnection
from ownchart.models.provider_connector import ProviderConnector
from ownchart.models.sensemaking_candidate import SensemakingCandidate
from ownchart.models.sensemaking_job import SensemakingJob
from ownchart.models.source_document import SourceDocument
from ownchart.models.topic import Topic
from ownchart.models.topic_brief import TopicBrief
from ownchart.models.user import User
from ownchart.routes import auth as auth_routes

LIVE = os.environ.get("OWNCHART_LIVE_PG_TESTS") == "1"
DATABASE_URL = os.environ.get("OWNCHART_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not (LIVE and DATABASE_URL),
    reason="live Postgres authz tests need OWNCHART_LIVE_PG_TESTS=1 and OWNCHART_DATABASE_URL",
)

SCRATCH_PREFIX = "oc_authz_"
SAFE_DB_NAME = re.compile(r"^[A-Za-z0-9_]+$")

# Upper-case letters outside A-F, so neither can appear inside a UUID or a
# hex digest.
ALPHA_MARK = "ALPHAZQX"
BRAVO_MARK = "BRAVOZQX"

SHARED_SLUG = "knee"
NOW = datetime.now(UTC)
EVENT_DAY = datetime(2024, 6, 1, 15, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Route inventory (no database needed; test_cross_record_authz_matrix.py
# pins it in the fast suite)


@dataclass(frozen=True)
class RouteInfo:
    method: str
    path: str
    record_scoped: bool  # depends on get_auth_context
    min_role: str | None  # require_role(...) value, if any
    admin_only: bool


def _walk(dependant: Any) -> Iterator[Any]:
    for sub in dependant.dependencies:
        yield sub.call
        yield from _walk(sub)


def _role_of(call: Any) -> str | None:
    if getattr(call, "__qualname__", "") != "require_role.<locals>._dep":
        return None
    for cell in call.__closure__ or ():
        try:
            value = cell.cell_contents
        except ValueError:
            continue
        if isinstance(value, str):
            return value
    return None


def _api_routes(routes: list[Any], prefix: str = "") -> Iterator[tuple[str, APIRoute]]:
    for r in routes:
        if isinstance(r, APIRoute):
            yield prefix + r.path, r
        elif hasattr(r, "original_router"):
            ctx = r.include_context
            yield from _api_routes(r.original_router.routes, prefix + getattr(ctx, "prefix", ""))
        elif hasattr(r, "routes"):
            yield from _api_routes(r.routes, prefix + getattr(r, "path", ""))


def route_inventory() -> list[RouteInfo]:
    from ownchart.main import app
    from ownchart.routes.admin import require_instance_admin

    out: list[RouteInfo] = []
    for path, route in _api_routes(list(app.routes)):
        calls = list(_walk(route.dependant))
        roles = [r for r in (_role_of(c) for c in calls) if r]
        for method in sorted(route.methods or ()):
            if method == "HEAD":
                continue
            out.append(
                RouteInfo(
                    method=method,
                    path=path,
                    record_scoped=get_auth_context in calls,
                    min_role=roles[0] if roles else None,
                    admin_only=require_instance_admin in calls,
                )
            )
    return out


# ---------------------------------------------------------------------------
# Scratch database per test


@dataclass
class Scratch:
    name: str
    engine: AsyncEngine
    sessions: async_sessionmaker[AsyncSession]


def _quote(name: str) -> str:
    if not SAFE_DB_NAME.match(name):
        pytest.fail(f"refusing database name {name!r}: letters, digits and _ only")
    return f'"{name}"'


@pytest.fixture
async def scratch() -> AsyncIterator[Scratch]:
    base = make_url(DATABASE_URL)
    template_q = _quote(base.database or "")
    template_engine = create_async_engine(base, poolclass=NullPool)
    try:
        async with template_engine.connect() as conn:
            users = int((await conn.execute(text("SELECT count(*) FROM users"))).scalar_one())
    finally:
        await template_engine.dispose()
    if users:
        pytest.fail(
            f"{base.database} has {users} users; point OWNCHART_DATABASE_URL at a freshly "
            "migrated, empty database"
        )

    name = f"{SCRATCH_PREFIX}{uuid.uuid4().hex[:12]}"
    maintenance = create_async_engine(
        base.set(database="postgres"), poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )
    async with maintenance.connect() as conn:
        await conn.execute(text(f"CREATE DATABASE {_quote(name)} TEMPLATE {template_q}"))
    engine = create_async_engine(base.set(database=name), poolclass=NullPool)
    try:
        yield Scratch(name, engine, async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()
        async with maintenance.connect() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS {_quote(name)} WITH (FORCE)"))
            left = await conn.execute(
                text("SELECT count(*) FROM pg_database WHERE datname = :n"), {"n": name}
            )
            assert int(left.scalar_one()) == 0, f"scratch database {name} was not dropped"
        await maintenance.dispose()


@pytest.fixture
async def client(
    scratch: Scratch, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    from ownchart.main import app

    # Exports write under data_dir; keep them in the test's tmp dir.
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)

    async def scratch_session() -> AsyncIterator[AsyncSession]:
        async with scratch.sessions() as session:
            yield session

    # Background tasks and workers open their own sessions from
    # core.db.SessionLocal (some bound at import); point every copy at the
    # scratch database so their writes are checked too.
    import sys as _sys

    from ownchart.core import db as core_db

    original = core_db.SessionLocal
    for mod in list(_sys.modules.values()):
        if (getattr(mod, "__name__", "") or "").startswith("ownchart") and getattr(
            mod, "SessionLocal", None
        ) is original:
            monkeypatch.setattr(mod, "SessionLocal", scratch.sessions)

    previous = app.dependency_overrides.get(get_session)
    app.dependency_overrides[get_session] = scratch_session
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            yield c
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_session, None)
        else:
            app.dependency_overrides[get_session] = previous


class ModelTap:
    """Stands in for every LLM provider. call_with_tool is the one path to a
    model, and it resolves the provider through
    ``anthropic_client.resolve_provider``; the tap records each request and
    fails it, so nothing leaves the host and the test can read exactly what
    would have been sent."""

    key = "anthropic"

    def __init__(self) -> None:
        self.requests: list[str] = []

    async def call(self, request: Any) -> Any:
        self.requests.append(json.dumps(
            {"system": request.system, "messages": request.messages}, default=str
        ))
        raise RuntimeError("model tap: no outbound call in tests")

    def leaked(self, marker: str) -> list[str]:
        return [r[:300] for r in self.requests if marker.lower() in r.lower()]


@pytest.fixture
def model_tap(monkeypatch: pytest.MonkeyPatch) -> ModelTap:
    from ownchart.llm import anthropic_client

    tap = ModelTap()
    monkeypatch.setattr(anthropic_client, "resolve_provider", lambda *_a, **_k: tap)
    return tap


# ---------------------------------------------------------------------------
# Seed


@dataclass
class RecordIds:
    """Every id a route can take, for one record. Keys match path params."""

    record: uuid.UUID
    marker: str
    ids: dict[str, str] = field(default_factory=dict)


@dataclass
class Actor:
    user_id: uuid.UUID
    cookie: str  # full Cookie header value
    device_token: str | None = None

    def headers(self, record: uuid.UUID | None = None) -> dict[str, str]:
        h = {"cookie": self.cookie}
        if record is not None:
            h[HEADER_PERSON_RECORD] = str(record)
        return h


@dataclass
class World:
    a: RecordIds
    b: RecordIds
    x_record: uuid.UUID
    actors: dict[str, Actor]


def _cookie(user: User, active_record: uuid.UUID | None = None) -> str:
    payload = auth_routes._compose_session_payload(
        user_id=str(user.id),
        active_record_id=str(active_record) if active_record else None,
        session_token_version=user.session_token_version,
    )
    return f"{get_settings().session_cookie_name}={sign_session(payload)}"


async def _seed_record(
    s: AsyncSession, owner: User, rec: PersonRecord, mark: str, connector: ProviderConnector
) -> RecordIds:
    out = RecordIds(record=rec.id, marker=mark)
    tok = secrets.token_hex(4)

    src = SourceDocument(
        owner_user_id=owner.id, person_record_id=rec.id, source_type="pdf",
        original_filename=f"{mark} discharge.pdf", source_label=f"{mark} discharge summary",
        storage_uri=f"/nonexistent/{tok}.pdf", hash=secrets.token_hex(32),
        mime_type="application/pdf", acquired_at=EVENT_DAY,
    )
    s.add(src)
    await s.flush()
    anchor = EvidenceAnchor(
        source_document_id=src.id, person_record_id=rec.id, anchor_type="page",
        page_number=1, text_excerpt=f"{mark} excerpt: left knee arthroscopy",
    )
    s.add(anchor)
    await s.flush()
    facts = [
        ExtractedFact(
            person_record_id=rec.id, fact_type="procedure",
            label=f"{mark} left knee arthroscopy", description=f"{mark} description",
            date_start=EVENT_DAY + timedelta(days=i), extraction_method="fhir_r4",
            evidence_anchor_ids=[anchor.id], significance="major_procedure",
            review_state="needs_review",
        )
        for i in range(2)
    ]
    s.add_all(facts)
    await s.flush()

    topic = Topic(
        person_record_id=rec.id, name=f"{mark} Knee", slug=SHARED_SLUG,
        aliases=[f"{mark} alias"], label_patterns=["knee"], related_concepts=[],
        description=f"{mark} topic", created_by=owner.id,
    )
    own_topic = Topic(
        person_record_id=rec.id, name=f"{mark} Own", slug=f"own-{tok}",
        aliases=[], label_patterns=["knee"], related_concepts=[], created_by=owner.id,
    )
    s.add_all([topic, own_topic])
    await s.flush()
    s.add(TopicBrief(
        person_record_id=rec.id, topic_id=topic.id, prompt_version="v1",
        narrative=f"{mark} brief narrative",
    ))
    s.add(TopicBrief(
        person_record_id=rec.id, topic_id=own_topic.id, prompt_version="v1",
        narrative=f"{mark} own brief narrative",
    ))
    s.add(BriefMessage(
        topic_id=own_topic.id, user_id=owner.id, role="user",
        content=f"{mark} brief question", person_record_id=rec.id,
    ))

    conv = Conversation(
        user_id=owner.id, person_record_id=rec.id, title=f"{mark} chat", kind="ask", scope={},
    )
    s.add(conv)
    await s.flush()
    s.add(ConversationMessage(
        conversation_id=conv.id, user_id=owner.id, person_record_id=rec.id,
        role="user", content=f"{mark} question",
    ))

    episode = Episode(
        user_id=owner.id, person_record_id=rec.id, title=f"{mark} knee surgery",
        aliases=[f"{mark} ep alias"], summary=f"{mark} episode summary",
        date_start=EVENT_DAY, primary_fact_id=facts[0].id,
    )
    s.add(episode)

    run = ModelRun(
        provider="anthropic", model="test-model", purpose=f"{mark} purpose",
        user_id=owner.id, person_record_id=rec.id, input_source_ids=[src.id],
        prompt_version="v1", consent_state=True,
    )
    s.add(run)
    await s.flush()
    job = SensemakingJob(
        user_id=owner.id, person_record_id=rec.id, job_type="source_summary",
        status="completed", privacy_mode="summary", scope={"source_id": str(src.id)},
        model_run_id=run.id,
    )
    s.add(job)
    await s.flush()
    cand = SensemakingCandidate(
        user_id=owner.id, person_record_id=rec.id, job_id=job.id,
        candidate_type="source_summary", title=f"{mark} candidate",
        summary_text=f"{mark} candidate summary", payload={}, source_ids=[src.id],
        fact_ids=[f.id for f in facts], disposition="pending",
    )
    s.add(cand)
    s.add(ExtractionJob(
        source_document_id=src.id, person_record_id=rec.id, user_id=owner.id,
        status="completed", total_pages=1, completed_pages=1,
    ))

    cal = CalendarSource(
        person_record_id=rec.id, user_id=owner.id, adapter_type="ios_eventkit",
        external_id=f"cal-{tok}", display_name=f"{mark} calendar",
        privacy_mode="title_and_time", connected_at=NOW,
    )
    s.add(cal)
    await s.flush()
    s.add(CalendarEvent(
        person_record_id=rec.id, calendar_source_id=cal.id, external_id=f"ev-{tok}",
        external_modified_at=NOW, start_at=NOW - timedelta(days=1),
        end_at=NOW - timedelta(days=1) + timedelta(hours=1), title=f"{mark} appointment",
        privacy_mode_applied="title_and_time",
    ))
    gcred = CalendarOAuthCredential(
        user_id=owner.id, person_record_id=rec.id, provider="google",
        google_account_email=f"{mark.lower()}-{tok}@example.com",
        refresh_token_enc=b"not-a-real-token", scope_granted="calendar.readonly",
        status="connected",
    )
    s.add(gcred)

    conn = ProviderConnection(
        user_id=owner.id, person_record_id=rec.id, connector_id=connector.id,
        patient_display_name=f"{mark} patient", status="connected",
    )
    s.add(conn)

    export = ExportJob(
        person_record_id=rec.id, user_id=owner.id, requested_format="txt",
        status="completed", completed_at=NOW, expires_at=NOW + timedelta(days=3),
    )
    s.add(export)
    await s.flush()
    s.add(ExportFile(
        export_job_id=export.id, person_record_id=rec.id, file_type="txt",
        storage_uri=f"/nonexistent/{tok}.txt", byte_size=1,
    ))

    push = AutoExportToken(
        user_id=owner.id, person_record_id=rec.id, label=f"{mark} push token",
        token_hash=secrets.token_hex(32),
    )
    s.add(push)
    invite = Invitation(
        invited_email=f"invitee-{tok}@example.com", target_person_record_id=rec.id,
        create_new_record=False, role="viewer", token_hash=secrets.token_hex(32),
        token_lookup_prefix=secrets.token_hex(4), expires_at=NOW + timedelta(days=7),
        created_by_user_id=owner.id,
    )
    s.add(invite)
    device = DeviceToken(
        user_id=owner.id, name=f"{mark} iphone", hashed_token=secrets.token_hex(32),
    )
    s.add(device)
    llm = LlmProviderCredential(
        user_id=owner.id, provider="anthropic", auth_kind="api_key",
        encrypted_secret=b"not-a-real-key", label=f"{mark} key",
    )
    s.add(llm)
    await s.flush()
    owner_membership = (await s.execute(
        select(Membership)
        .where(Membership.user_id == owner.id)
        .where(Membership.person_record_id == rec.id)
    )).scalar_one()

    out.ids = {
        "source_id": str(src.id),
        "anchor_id": str(anchor.id),
        "fact_id": str(facts[0].id),
        "fact_id_2": str(facts[1].id),
        "slug": own_topic.slug,
        "shared_slug": SHARED_SLUG,
        "conv_id": str(conv.id),
        "episode_id": str(episode.id),
        "candidate_id": str(cand.id),
        "job_id": str(job.id),
        "model_run_id": str(run.id),
        "calendar_source_id": str(cal.id),
        "credential_id": str(gcred.id),
        "conn_id": str(conn.id),
        "export_id": str(export.id),
        "token_id": str(push.id),
        "invitation_id": str(invite.id),
        "device_token_id": str(device.id),
        "llm_cred_id": str(llm.id),
        "record_id": str(rec.id),
        "membership_id": str(owner_membership.id),
    }
    return out


async def _seed_member_rows(
    scratch: Scratch, user_id: uuid.UUID, rec: RecordIds
) -> dict[str, str]:
    """Rows a non-owner member owns on a shared record: their own
    conversation, event, sensemaking job and candidate, and export. These
    routes check the user first, so only rows the caller owns exercise the
    record check behind it."""
    async with scratch.sessions() as s:
        event.listen(s.sync_session, "before_flush", _stamp_timestamps)
        mark, tok = rec.marker, secrets.token_hex(4)
        conv = Conversation(user_id=user_id, person_record_id=rec.record,
                            title=f"{mark} member chat", kind="ask", scope={})
        s.add(conv)
        await s.flush()
        s.add(ConversationMessage(conversation_id=conv.id, user_id=user_id,
                                  person_record_id=rec.record, role="user",
                                  content=f"{mark} member question"))
        episode = Episode(user_id=user_id, person_record_id=rec.record,
                          title=f"{mark} member event", aliases=[f"{mark} member alias"],
                          summary=f"{mark} member summary", date_start=EVENT_DAY,
                          primary_fact_id=uuid.UUID(rec.ids["fact_id"]))
        job = SensemakingJob(user_id=user_id, person_record_id=rec.record,
                             job_type="source_summary", status="completed",
                             privacy_mode="summary", scope={"source_id": rec.ids["source_id"]})
        s.add_all([episode, job])
        await s.flush()
        cand = SensemakingCandidate(
            user_id=user_id, person_record_id=rec.record, job_id=job.id,
            candidate_type="source_summary", title=f"{mark} member candidate",
            summary_text=f"{mark} member summary", payload={},
            source_ids=[uuid.UUID(rec.ids["source_id"])], disposition="pending",
        )
        export = ExportJob(person_record_id=rec.record, user_id=user_id,
                           requested_format="txt", status="completed", completed_at=NOW,
                           expires_at=NOW + timedelta(days=3))
        s.add_all([cand, export])
        await s.flush()
        s.add(ExportFile(export_job_id=export.id, person_record_id=rec.record,
                         file_type="txt", storage_uri=f"/nonexistent/{tok}.txt", byte_size=1))
        await s.commit()
        return {"conv_id": str(conv.id), "episode_id": str(episode.id),
                "job_id": str(job.id), "candidate_id": str(cand.id),
                "export_id": str(export.id)}


def _stamp_timestamps(session: Any, _ctx: Any, _instances: Any) -> None:
    # Several models leave created_at/updated_at to the app code that
    # normally creates them; the seed fills them the same way.
    for obj in session.new:
        for attr in ("created_at", "updated_at", "requested_at", "connected_at"):
            if hasattr(obj, attr) and getattr(obj, attr) is None:
                setattr(obj, attr, NOW)


async def _seed(scratch: Scratch) -> World:
    async with scratch.sessions() as s:
        event.listen(s.sync_session, "before_flush", _stamp_timestamps)
        def user(label: str, *, admin: bool = False) -> User:
            # Everyone has granted AI consent, so the consent gate can never
            # be the thing that stops a cross-record request: the record
            # check has to.
            return User(
                email=f"{label}-{secrets.token_hex(3)}@example.com",
                password_hash=secrets.token_hex(16), is_instance_admin=admin,
                email_verified=True, email_verified_at=NOW, phi_consent_granted=True,
            )

        users = {k: user(k, admin=(k == "x")) for k in ("a", "b", "c", "d", "e", "x")}
        s.add_all(users.values())
        await s.flush()

        def record(owner: User, mark: str) -> PersonRecord:
            return PersonRecord(
                display_name=f"{mark} Person", is_self=True, created_by_user_id=owner.id,
            )

        rec_a, rec_b = record(users["a"], ALPHA_MARK), record(users["b"], BRAVO_MARK)
        rec_x = record(users["x"], "ADMIN")
        s.add_all([rec_a, rec_b, rec_x])
        await s.flush()
        users["a"].default_person_record_id = rec_a.id
        users["b"].default_person_record_id = rec_b.id
        users["x"].default_person_record_id = rec_x.id
        s.add_all([
            Membership(user_id=users["a"].id, person_record_id=rec_a.id, role="owner"),
            Membership(user_id=users["b"].id, person_record_id=rec_b.id, role="owner"),
            Membership(user_id=users["c"].id, person_record_id=rec_a.id, role="viewer"),
            Membership(user_id=users["d"].id, person_record_id=rec_a.id, role="caregiver"),
            Membership(
                user_id=users["e"].id, person_record_id=rec_a.id, role="caregiver",
                revoked_at=NOW - timedelta(days=1),
            ),
            Membership(user_id=users["x"].id, person_record_id=rec_x.id, role="owner"),
        ])
        connector = ProviderConnector(
            slug=f"oc27-{secrets.token_hex(3)}", name="Test EHR",
            fhir_base="https://fhir.invalid/r4", enabled=True,
        )
        s.add(connector)
        await s.flush()

        a = await _seed_record(s, users["a"], rec_a, ALPHA_MARK, connector)
        b = await _seed_record(s, users["b"], rec_b, BRAVO_MARK, connector)

        # B also signs in with a device token, the iOS path.
        raw = secrets.token_urlsafe(32)
        s.add(DeviceToken(
            user_id=users["b"].id, name="b bearer",
            hashed_token=hashlib.sha256(raw.encode()).hexdigest(),
        ))
        await s.commit()

        actors = {k: Actor(u.id, _cookie(u)) for k, u in users.items()}
        actors["b"].device_token = raw
        # B with a web session pinned to record A (a forged or stale pin).
        actors["b_pin_a"] = Actor(users["b"].id, _cookie(users["b"], rec_a.id))
        return World(a=a, b=b, x_record=rec_x.id, actors=actors)


# ---------------------------------------------------------------------------
# Helpers


def _fill(path: str, ids: dict[str, str]) -> str:
    """Fill path params from a record's ids; unknown params get a valid
    placeholder so the request reaches the auth dependency."""
    defaults = {
        "page_number": "1", "size": "sm", "alias": "x", "item_id": "fact:x",
        "conn_id_or_slug": ids["conn_id"], "user_id": ids["record_id"],
        "source_episode_id": ids["episode_id"], "target_episode_id": ids["episode_id"],
        "cred_id": ids["llm_cred_id"],
    }

    def sub(m: re.Match[str]) -> str:
        key = m.group(1).split(":")[0]
        return ids.get(key) or defaults.get(key) or str(uuid.uuid4())

    return re.sub(r"\{([^}]+)\}", sub, path)


def _code(r: httpx.Response) -> str | None:
    try:
        detail = r.json().get("detail")
    except (ValueError, AttributeError):
        return None
    return detail.get("code") if isinstance(detail, dict) else None


async def _send(
    client: httpx.AsyncClient, method: str, path: str, headers: dict[str, str],
    body: Any = None, params: dict[str, str] | None = None,
) -> httpx.Response:
    if method in ("GET", "DELETE") and body is None:
        return await client.request(method, path, headers=headers, params=params)
    return await client.request(
        method, path, headers=headers, params=params, json={} if body is None else body
    )


def _has(r: httpx.Response, marker: str) -> bool:
    """Case-insensitive: emails and slugs carry the marker lower-cased."""
    m = marker.lower()
    return m in r.text.lower() or m in json.dumps(dict(r.headers)).lower()


def _leaks(r: httpx.Response, marker: str) -> bool:
    return _has(r, marker)


def _rows_sql(table: str, column: str) -> str:
    """Every row of ``table`` where ``column`` = :v, as text. Table and
    column names come from information_schema or this file, never from a
    request, and are checked before they are quoted."""
    if not (SAFE_DB_NAME.match(table) and SAFE_DB_NAME.match(column)):
        pytest.fail(f"refusing identifier {table!r}.{column!r}")
    return f'SELECT t::text FROM "{table}" t WHERE "{column}" = :v'  # noqa: S608


async def _record_tables(conn: Any) -> list[str]:
    rows = await conn.execute(text(
        "SELECT table_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND column_name = 'person_record_id' "
        "ORDER BY table_name"
    ))
    return [str(r[0]) for r in rows]


async def _fingerprint(scratch: Scratch, world: World) -> dict[str, str]:
    """md5 of every row that belongs to record A or to its owner."""
    a_user = world.actors["a"].user_id
    rec = world.a.record
    queries: dict[str, tuple[str, uuid.UUID]] = {}
    out: dict[str, str] = {}
    async with scratch.engine.connect() as conn:
        for t in await _record_tables(conn):
            queries[t] = (_rows_sql(t, "person_record_id"), rec)
        queries["person_records"] = (_rows_sql("person_records", "id"), rec)
        queries["invitations"] = (_rows_sql("invitations", "target_person_record_id"), rec)
        for t in ("device_tokens", "llm_provider_credentials", "user_settings",
                  "healthkit_sync_cursors"):
            queries[t] = (_rows_sql(t, "user_id"), a_user)
        queries["users"] = (_rows_sql("users", "id"), a_user)
        for name, (sql, value) in queries.items():
            rows = sorted(str(r[0]) for r in await conn.execute(text(sql), {"v": value}))
            out[name] = hashlib.md5("\n".join(rows).encode()).hexdigest()  # noqa: S324
    return out


async def _copies_into(scratch: Scratch, target: RecordIds, source: RecordIds) -> list[str]:
    """Rows of ``target``'s record that mention any id or the marker of
    ``source``'s record: something was copied or linked across."""
    # The shared slug is in both records by design; every other id is unique.
    needles = {source.marker.lower(), *(v for k, v in source.ids.items() if k != "shared_slug")}
    hits: list[str] = []
    async with scratch.engine.connect() as conn:
        for t in await _record_tables(conn):
            rows = await conn.execute(
                text(_rows_sql(t, "person_record_id")), {"v": target.record}
            )
            for (row,) in rows:
                low = str(row).lower()
                found = sorted(n for n in needles if n.lower() in low)
                if found:
                    hits.append(f"{t}: {found} in {str(row)[:240]}")
    return hits


# ---------------------------------------------------------------------------
# 1. Every record-scoped route: auth, revocation, header/pin/bearer substitution


async def test_inventory_finds_the_record_scoped_routes() -> None:
    inv = route_inventory()
    scoped = [r for r in inv if r.record_scoped]
    # A collapse here means the walk stopped seeing dependencies, which would
    # turn every test below into a no-op.
    assert len(scoped) >= 110, len(scoped)
    assert any(r.min_role == "caregiver" for r in scoped)
    assert any(r.min_role == "owner" for r in scoped)
    assert sum(r.admin_only for r in inv) >= 10


async def test_every_record_scoped_route_refuses_outsiders(
    scratch: Scratch, client: httpx.AsyncClient
) -> None:
    world = await _seed(scratch)
    b, e = world.actors["b"], world.actors["e"]
    rec_a = world.a.record
    failures: list[str] = []
    scoped = [r for r in route_inventory() if r.record_scoped]

    for r in scoped:
        path = _fill(r.path, world.a.ids)
        cases: list[tuple[str, dict[str, str], int, str | None]] = [
            ("anonymous", {}, 401, None),
            ("anonymous+header A", {HEADER_PERSON_RECORD: str(rec_a)}, 401, None),
            ("revoked E", e.headers(), 403, "no_memberships"),
            ("revoked E+header A", e.headers(rec_a), 403, "no_memberships"),
            ("B+header A", b.headers(rec_a), 403, "record_access_revoked"),
            ("B pinned to A", world.actors["b_pin_a"].headers(), 403, "record_access_revoked"),
            (
                "B bearer+header A",
                {"authorization": f"Bearer {b.device_token}", HEADER_PERSON_RECORD: str(rec_a)},
                403,
                "record_access_revoked",
            ),
            ("B+header unknown", b.headers(uuid.uuid4()), 403, "record_access_revoked"),
        ]
        for label, headers, want, code in cases:
            resp = await _send(client, r.method, path, headers)
            if resp.status_code != want or (code and _code(resp) != code):
                failures.append(
                    f"{label}: {r.method} {r.path} -> {resp.status_code} {resp.text[:160]}"
                )
            elif _leaks(resp, ALPHA_MARK):
                failures.append(f"{label}: {r.method} {r.path} leaked record A")
    assert not failures, "\n".join(failures)


# ---------------------------------------------------------------------------
# 2. Role gates


async def test_viewer_and_caregiver_role_gates(
    scratch: Scratch, client: httpx.AsyncClient
) -> None:
    world = await _seed(scratch)
    rec_a = world.a.record
    before = await _fingerprint(scratch, world)
    failures: list[str] = []
    for r in route_inventory():
        if not r.record_scoped or r.min_role in (None, "viewer"):
            continue
        path = _fill(r.path, world.a.ids)
        gated = [("viewer C", world.actors["c"])]
        if r.min_role == "owner":
            gated.append(("caregiver D", world.actors["d"]))
        for label, actor in gated:
            resp = await _send(client, r.method, path, actor.headers(rec_a))
            if resp.status_code != 403 or _code(resp) != "insufficient_role":
                failures.append(
                    f"{label}: {r.method} {r.path} (needs {r.min_role}) -> "
                    f"{resp.status_code} {resp.text[:160]}"
                )
    assert not failures, "\n".join(failures)
    # Refused writes wrote nothing.
    assert await _fingerprint(scratch, world) == before

    # The writes a viewer may make are pinned: each acts on the viewer's
    # own rows (conversations, dismissals) or checks ownership inside the
    # handler (invitations). A new ungated write route fails here.
    ungated = sorted(
        f"{r.method} {r.path}" for r in route_inventory()
        if r.record_scoped and r.min_role in (None, "viewer") and r.method != "GET"
    )
    assert ungated == sorted(VIEWER_WRITES), ungated


VIEWER_WRITES = [
    "POST /api/conversations",
    "POST /api/conversations/{conv_id}/messages",
    "PATCH /api/conversations/{conv_id}",
    "DELETE /api/conversations/{conv_id}",
    "POST /api/conversations/{conv_id}/suggest-topic",
    "POST /api/topics/{slug}/conversation",
    "POST /api/discover/{item_id:path}/dismiss",
    "POST /api/discover/{item_id:path}/undismiss",
    "POST /api/invitations",
    "DELETE /api/invitations/{invitation_id}",
    "DELETE /api/invitations/records/{record_id}/members/{membership_id}",
    "POST /api/ask",
    # Fills the viewer's own per-user insight cache; GET /api/home/ai-partner
    # (viewer) schedules the same build. Refresh stays caregiver-gated.
    "POST /api/home/insight",
]

CAL_WINDOW = {
    "start_at": (NOW - timedelta(days=30)).isoformat(),
    "end_at": (NOW + timedelta(days=30)).isoformat(),
}

VIEWER_READS: list[tuple[str, dict[str, str] | None]] = [
    ("/api/sources", None),
    ("/api/sources/{source_id}", None),
    ("/api/sources/{source_id}/anchors", None),
    ("/api/facts", None),
    ("/api/facts/{fact_id}", None),
    ("/api/topics", None),
    ("/api/topics/{shared_slug}", None),
    ("/api/topics/{slug}/brief", None),
    ("/api/timeline/period", {"start": "2024-01-01T00:00:00Z", "end": "2025-01-01T00:00:00Z"}),
    ("/api/calendar/events", CAL_WINDOW),
    ("/api/calendar/sources", None),
]

# Rows owned by the acting user, not by the record: another member of the
# same record does not see them. Pinned so a change to that rule is a
# visible decision, not a side effect.
USER_OWNED_READS: list[str] = [
    "/api/conversations/{conv_id}",
    "/api/episodes/{episode_id}",
    "/api/sensemaking/jobs/{job_id}",
]


async def test_viewer_and_caregiver_can_read_record_a(
    scratch: Scratch, client: httpx.AsyncClient
) -> None:
    world = await _seed(scratch)
    failures: list[str] = []
    for who in ("c", "d"):
        actor = world.actors[who]
        for path, params in VIEWER_READS:
            resp = await client.get(
                _fill(path, world.a.ids), headers=actor.headers(world.a.record), params=params
            )
            if resp.status_code != 200 or not _has(resp, ALPHA_MARK):
                failures.append(f"{who}: GET {path} -> {resp.status_code} {resp.text[:160]}")
        for path in USER_OWNED_READS:
            resp = await client.get(
                _fill(path, world.a.ids), headers=actor.headers(world.a.record)
            )
            if resp.status_code != 404 or _leaks(resp, ALPHA_MARK):
                failures.append(f"{who}: GET {path} (user-owned) -> {resp.status_code}")
        # The model-run catalog is an instance-admin surface.
        resp = await client.get(
            _fill("/api/audit/model-runs/{model_run_id}", world.a.ids),
            headers=actor.headers(world.a.record),
        )
        if resp.status_code != 403 or _leaks(resp, ALPHA_MARK):
            failures.append(f"{who}: GET /api/audit/model-runs/{{id}} -> {resp.status_code}")
    assert not failures, "\n".join(failures)


async def test_role_boundaries_inside_record_a(
    scratch: Scratch, client: httpx.AsyncClient
) -> None:
    world = await _seed(scratch)
    rec_a = world.a.record
    a_ids = world.a.ids
    c, d = world.actors["c"], world.actors["d"]

    # Viewer: exports are owner/caregiver only (RELEASE_NOTES_BETA1).
    r = await client.post("/api/exports", headers=c.headers(rec_a), json={})
    assert r.status_code == 403 and _code(r) == "insufficient_role", r.text
    r = await client.get(f"/api/exports/{a_ids['export_id']}", headers=c.headers(rec_a))
    assert r.status_code == 403, r.text

    # Only owners invite to a record.
    invite = {
        "invited_email": "new-person@example.com", "target_kind": "existing_record",
        "target_person_record_id": str(rec_a), "role": "owner",
    }
    for actor in (c, d):
        r = await client.post("/api/invitations", headers=actor.headers(rec_a), json=invite)
        assert r.status_code == 403 and _code(r) == "not_owner_of_record", r.text
        r = await client.delete(
            f"/api/invitations/{a_ids['invitation_id']}", headers=actor.headers(rec_a)
        )
        assert r.status_code in (403, 404), r.text

    # Conversations, provider connections, device tokens and LLM keys are
    # the acting user's own, even inside a shared record.
    for actor in (c, d):
        for method, path in (
            ("GET", f"/api/conversations/{a_ids['conv_id']}"),
            ("DELETE", f"/api/conversations/{a_ids['conv_id']}"),
            ("PATCH", f"/api/conversations/{a_ids['conv_id']}"),
        ):
            r = await _send(client, method, path, actor.headers(rec_a),
                            body={"title": "x"} if method == "PATCH" else None)
            assert r.status_code == 404, (method, path, r.status_code, r.text)
            assert not _leaks(r, ALPHA_MARK)
        r = await client.get("/api/conversations", headers=actor.headers(rec_a))
        assert r.status_code == 200 and ALPHA_MARK not in r.text, r.text
        r = await client.get("/api/connectors", headers=actor.headers(rec_a))
        assert r.status_code == 200 and f"{ALPHA_MARK} patient" not in r.text, r.text

    # Caregiver writes to the shared record; the owner sees it.
    r = await client.patch(
        f"/api/facts/{a_ids['fact_id']}", headers=d.headers(rec_a),
        json={"assertion_type": "correct", "canonical_label": "caregiver fix"},
    )
    assert r.status_code == 200, r.text
    r = await client.get(f"/api/facts/{a_ids['fact_id']}", headers=world.actors["a"].headers())
    assert r.status_code == 200 and "caregiver fix" in r.text, r.text

    # The viewer cannot.
    r = await client.patch(
        f"/api/facts/{a_ids['fact_id_2']}", headers=c.headers(rec_a),
        json={"assertion_type": "reject"},
    )
    assert r.status_code == 403 and _code(r) == "insufficient_role", r.text


async def test_admin_routes_refuse_non_admins(
    scratch: Scratch, client: httpx.AsyncClient
) -> None:
    world = await _seed(scratch)
    admin_routes = [r for r in route_inventory() if r.admin_only]
    assert admin_routes
    failures: list[str] = []
    for r in admin_routes:
        path = _fill(r.path, {**world.a.ids, "user_id": str(world.actors["a"].user_id)})
        for who in ("a", "b", "c", "d", "e"):
            resp = await _send(client, r.method, path, world.actors[who].headers())
            if resp.status_code != 403:
                failures.append(f"{who}: {r.method} {r.path} -> {resp.status_code}")
            elif _leaks(resp, ALPHA_MARK):
                failures.append(f"{who}: {r.method} {r.path} leaked record A")
        resp = await _send(client, r.method, path, {})
        if resp.status_code != 401:
            failures.append(f"anonymous: {r.method} {r.path} -> {resp.status_code}")
    # Instance admin is not a record role: X has no membership on A, so
    # every record route refuses X for record A like any outsider.
    for r in route_inventory():
        if not r.record_scoped:
            continue
        resp = await _send(client, r.method, _fill(r.path, world.a.ids),
                           world.actors["x"].headers(world.a.record))
        if resp.status_code != 403 or _code(resp) != "record_access_revoked":
            failures.append(f"admin X+header A: {r.method} {r.path} -> {resp.status_code}")
    # Positive control: the admin reaches the read routes.
    x = world.actors["x"]
    for r in admin_routes:
        if r.method == "GET" and "{" not in r.path:
            resp = await client.get(r.path, headers=x.headers())
            if resp.status_code != 200:
                failures.append(f"admin: GET {r.path} -> {resp.status_code}")
    assert not failures, "\n".join(failures)


# ---------------------------------------------------------------------------
# 3. ID substitution: B, on its own record, sends record A's ids


@dataclass(frozen=True)
class Probe:
    method: str
    path: str
    body: Any = None
    params: dict[str, str] | None = None
    # B's own ids through the same probe must succeed (2xx). Off for routes
    # that would call a model, an EHR or Google, or read a missing file.
    control: bool = True
    # Which ids fill each placeholder: "a" (the victim), "b" (the caller's
    # own record) or a mix for routes taking two ids.
    mix: tuple[tuple[str, str], ...] = ()
    allowed: tuple[int, ...] = (403, 404)
    # The app's own path template, when ``path`` renames a parameter to
    # say which id fills it (calendar ``{source_id}`` is not a document).
    route: str | None = None
    # Body or query fields this probe fills with the other record's ids,
    # as "body:<name>" / "query:<name>" (the coverage contract checks them).
    covers: tuple[str, ...] = ()

    @property
    def template(self) -> str:
        return self.route or self.path


def _subst(value: Any, ids: dict[str, str]) -> Any:
    """Replace strings that are exactly ``{key}`` with ids[key]."""
    if isinstance(value, str):
        m = re.fullmatch(r"\{(\w+)\}", value)
        return ids[m.group(1)] if m else value
    if isinstance(value, list):
        return [_subst(v, ids) for v in value]
    if isinstance(value, dict):
        return {k: _subst(v, ids) for k, v in value.items()}
    return value


def _body(probe: Probe, ids: dict[str, str]) -> Any:
    return None if probe.body is None else _subst(probe.body, ids)


PERIOD = {"start": "2024-01-01T00:00:00Z", "end": "2025-01-01T00:00:00Z"}

PROBES: list[Probe] = [
    # sources
    Probe("GET", "/api/sources/{source_id}"),
    Probe("PATCH", "/api/sources/{source_id}", {"caption": "probe"}),
    Probe("POST", "/api/sources/{source_id}/analyze", control=False),
    Probe("POST", "/api/sources/{source_id}/extract-facts", {}, control=False),
    Probe("GET", "/api/sources/{source_id}/extraction-status"),
    Probe("GET", "/api/sources/{source_id}/anchors"),
    Probe("GET", "/api/sources/{source_id}/page/{page_number}", control=False),
    Probe("GET", "/api/sources/{source_id}/thumb/{size}", control=False),
    Probe("GET", "/api/sources/{source_id}/contribution-summary"),
    Probe("GET", "/api/sources/{source_id}/review-summary"),
    Probe("POST", "/api/sources/{source_id}/sensemake", control=False),
    # A record-filtered list: another record's source id gives an empty
    # list, the same as a random id, so 200 is fine as long as nothing leaks.
    Probe("GET", "/api/sources/{source_id}/candidates", allowed=(200, 404)),
    Probe("GET", "/api/facts", params={"source_id": "{source_id}"}, allowed=(200,),
          covers=("query:source_id",)),
    # facts
    Probe("GET", "/api/facts/{fact_id}"),
    Probe("GET", "/api/facts/{fact_id}/context"),
    Probe("PATCH", "/api/facts/{fact_id}", {"assertion_type": "correct",
                                            "canonical_label": "probe"}),
    Probe("PATCH", "/api/facts/{fact_id}/significance", {"significance": "background"}),
    Probe("POST", "/api/facts/bulk", {"fact_ids": ["{fact_id}", "{fact_id_2}"],
                                      "assertion_type": "reject"}, allowed=(200,),
          covers=("body:fact_ids",)),
    # topics
    Probe("GET", "/api/topics/{slug}"),
    Probe("GET", "/api/topics/{slug}/clusters/{cluster_id}/facts", control=False),
    Probe("GET", "/api/topics/{slug}/brief"),
    Probe("POST", "/api/topics/{slug}/brief", control=False),
    Probe("GET", "/api/topics/{slug}/thread"),
    Probe("GET", "/api/topics/{slug}/conversations"),
    Probe("POST", "/api/topics/{slug}/conversation", control=False),
    Probe("POST", "/api/topics/{slug}/ask", {"question": "probe"}, control=False),
    Probe("POST", "/api/topics/{slug}/attach-conversation", {"conversation_id": "{conv_id}"},
          mix=(("slug", "b"), ("conv_id", "a")), control=False,
          covers=("body:conversation_id",)),
    Probe("POST", "/api/topics/{slug}/attach-conversation", {"conversation_id": "{conv_id}"},
          mix=(("slug", "a"), ("conv_id", "b")), control=False),
    # conversations
    Probe("GET", "/api/conversations/{conv_id}"),
    Probe("PATCH", "/api/conversations/{conv_id}", {"title": "probe"}),
    Probe("POST", "/api/conversations/{conv_id}/messages", {"content": "probe"}, control=False),
    Probe("GET", "/api/conversations/{conv_id}/candidates"),
    Probe("POST", "/api/conversations/{conv_id}/suggest-topic", control=False),
    Probe("POST", "/api/conversations/{conv_id}/save-as-topic", {"name": "probe"},
          control=False),
    Probe("DELETE", "/api/conversations/{conv_id}", control=False),
    # events (episodes)
    Probe("GET", "/api/episodes/{episode_id}"),
    Probe("PATCH", "/api/episodes/{episode_id}", {"summary": "probe"}),
    Probe("POST", "/api/episodes/{episode_id}/aliases", {"alias": "probe"}),
    Probe("DELETE", "/api/episodes/{episode_id}/aliases/{alias}", control=False),
    Probe("POST", "/api/episodes/{episode_id}/refresh-intelligence", control=False),
    Probe("POST", "/api/episodes/intelligence", {"fact_id": "{fact_id}"}, control=False,
          covers=("body:fact_id",)),
    Probe("POST", "/api/episodes/intelligence", {"episode_id": "{episode_id}"},
          control=False, covers=("body:episode_id",)),
    Probe("POST", "/api/episodes/from-candidate/{candidate_id}", {}, control=False),
    Probe("POST", "/api/episodes/from-conversation/{conv_id}", {"title": "probe"},
          control=False),
    Probe("POST", "/api/episodes/{episode_id}/attach-candidate/{candidate_id}",
          mix=(("episode_id", "b"), ("candidate_id", "a")), control=False),
    Probe("POST", "/api/episodes/{episode_id}/attach-candidate/{candidate_id}",
          mix=(("episode_id", "a"), ("candidate_id", "b")), control=False),
    Probe("POST", "/api/episodes/{episode_id}/attach-conversation",
          {"conversation_id": "{conv_id}"}, mix=(("episode_id", "b"), ("conv_id", "a")),
          control=False, covers=("body:conversation_id",)),
    Probe("POST", "/api/episodes/{episode_id}/attach-conversation",
          {"conversation_id": "{conv_id}"}, mix=(("episode_id", "a"), ("conv_id", "b")),
          control=False),
    Probe("POST", "/api/episodes/{source_episode_id}/merge-into/{target_episode_id}",
          mix=(("source_episode_id", "b"), ("target_episode_id", "a")), control=False),
    Probe("POST", "/api/episodes/{source_episode_id}/merge-into/{target_episode_id}",
          mix=(("source_episode_id", "a"), ("target_episode_id", "b")), control=False),
    # sensemaking
    Probe("GET", "/api/sensemaking/jobs/{job_id}"),
    Probe("PATCH", "/api/sensemaking/candidates/{candidate_id}", {"disposition": "dismissed"}),
    # exports
    Probe("GET", "/api/exports/{export_id}"),
    Probe("GET", "/api/exports/{export_id}/download", params={"file_type": "txt"},
          control=False),
    Probe("DELETE", "/api/exports/{export_id}", control=False),
    # model runs (an instance-admin surface: B is refused either way)
    Probe("GET", "/api/audit/model-runs/{model_run_id}", control=False),
    # calendar
    Probe("PATCH", "/api/calendar/sources/{calendar_source_id}", {"display_name": "probe"},
          route="/api/calendar/sources/{source_id}"),
    Probe("POST", "/api/calendar/ingest",
          {"calendar_source_id": "{calendar_source_id}", "events": []},
          covers=("body:calendar_source_id",)),
    Probe("DELETE", "/api/calendar/sources/{calendar_source_id}", control=False,
          route="/api/calendar/sources/{source_id}"),
    Probe("POST", "/api/calendar/google/credentials/{credential_id}/bind",
          {"external_id": "primary", "display_name": "probe"}, control=False),
    # connectors
    Probe("POST", "/api/connectors/{conn_id}/sync", control=False),
    Probe("POST", "/api/connectors/{conn_id}/disconnect", control=False),
    Probe("DELETE", "/api/connectors/{conn_id}", control=False,
          route="/api/connectors/{conn_id_or_slug}"),
    # tokens, credentials, invitations
    Probe("DELETE", "/api/auto-export/tokens/{token_id}", control=False),
    Probe("DELETE", "/api/invitations/{invitation_id}", control=False),
    Probe("POST", "/api/invitations", {"invited_email": "probe@example.com",
                                       "target_kind": "existing_record",
                                       "target_person_record_id": "{record_id}",
                                       "role": "owner"}, control=False,
          covers=("body:target_person_record_id",)),
    # Members of another record: B owns only B. With B's record id and A's
    # membership id, the membership is not in that record (404).
    Probe("GET", "/api/invitations/records/{record_id}/members"),
    Probe("DELETE", "/api/invitations/records/{record_id}/members/{membership_id}",
          control=False),
    Probe("DELETE", "/api/invitations/records/{record_id}/members/{membership_id}",
          control=False, mix=(("record_id", "b"),)),
    Probe("DELETE", "/api/auth/device/tokens/{device_token_id}", control=False,
          route="/api/auth/device/tokens/{token_id}"),
    Probe("DELETE", "/api/llm-providers/credentials/{llm_cred_id}", control=False,
          route="/api/llm-providers/credentials/{cred_id}"),
    Probe("POST", "/api/auth/set-active-record", {"person_record_id": "{record_id}"}),
    # timeline
    Probe("GET", "/api/timeline/period/cluster/facts",
          params={**PERIOD, "cluster_id": "{cluster_id}"}, allowed=(200, 404), control=False,
          covers=("query:cluster_id",)),
    # A record-filtered list keyed by a fact id: empty for another record's.
    Probe("GET", "/api/conversations", params={"anchor_fact_id": "{fact_id}"},
          allowed=(200,), covers=("query:anchor_fact_id",)),
]


def _probe_ids(probe: Probe, world: World, cluster_ids: dict[str, str], default: str
               ) -> dict[str, str]:
    by = {
        side: {
            **rec.ids,
            "cluster_id": cluster_ids[side],
            "source_episode_id": rec.ids["episode_id"],
            "target_episode_id": rec.ids["episode_id"],
        }
        for side, rec in (("a", world.a), ("b", world.b))
    }
    ids = dict(by[default])
    for key, side in probe.mix:
        ids[key] = by[side][key]
    return ids


async def _cluster_ids(client: httpx.AsyncClient, world: World) -> dict[str, str]:
    out = {}
    for side, rec in (("a", world.a), ("b", world.b)):
        owner = world.actors[side]
        r = await client.get(f"/api/topics/{rec.ids['slug']}", headers=owner.headers())
        assert r.status_code == 200, r.text
        clusters = r.json()["clusters"]
        assert clusters, f"record {side} topic has no clusters; the seed did not match"
        out[side] = str(clusters[0]["cluster_id"])
    return out


async def _substitute_record_a_ids(
    client: httpx.AsyncClient, scratch: Scratch, world: World, model_tap: ModelTap,
    headers: dict[str, str], skip: tuple[str, ...] = (),
) -> list[str]:
    """Send every probe with record A's ids while record B is active. Each
    answer must be refused without A's text, and afterwards no record-A row
    may have changed, no A text may have gone to a model, and nothing of A
    may have been copied into record B."""
    clusters = await _cluster_ids(client, world)
    before = await _fingerprint(scratch, world)
    failures: list[str] = []
    for probe in PROBES:
        if probe.path in skip:
            continue
        ids = _probe_ids(probe, world, clusters, default="a")
        resp = await _send(client, probe.method, _fill(probe.path, ids), headers,
                           _body(probe, ids), _subst(probe.params or {}, ids) or None)
        tag = f"{probe.method} {probe.path} {dict(probe.mix) or ''}"
        if resp.status_code not in probe.allowed:
            failures.append(f"{tag} -> {resp.status_code} {resp.text[:200]}")
        if _leaks(resp, ALPHA_MARK):
            failures.append(f"{tag} leaked record A: {resp.text[:200]}")
        if probe.path == "/api/facts/bulk" and resp.status_code == 200:
            if resp.json().get("updated") != 0:
                failures.append(f"{tag} updated record A facts: {resp.text}")
    after = await _fingerprint(scratch, world)
    failures += [f"record A rows changed: {k}" for k in before if before[k] != after.get(k)]
    failures += [f"record A text sent to a model: {r}" for r in model_tap.leaked(ALPHA_MARK)]
    copies = await _copies_into(scratch, world.b, world.a)
    failures += [f"copied into record B: {c}" for c in copies]
    return failures


async def test_owner_b_cannot_reach_record_a_by_id(
    scratch: Scratch, client: httpx.AsyncClient, model_tap: ModelTap
) -> None:
    world = await _seed(scratch)
    b = world.actors["b"]
    failures = await _substitute_record_a_ids(client, scratch, world, model_tap, b.headers())
    assert not failures, "\n".join(failures)

    # Positive controls: the same probes on B's own ids succeed, so each
    # refusal above came from the record check, not a malformed request.
    clusters = await _cluster_ids(client, world)
    controls: list[str] = []
    for probe in PROBES:
        if not probe.control:
            continue
        ids = _probe_ids(probe, world, clusters, default="b")
        resp = await _send(client, probe.method, _fill(probe.path, ids), b.headers(),
                           _body(probe, ids), _subst(probe.params or {}, ids) or None)
        if not 200 <= resp.status_code < 300:
            controls.append(f"{probe.method} {probe.path} -> {resp.status_code} "
                            f"{resp.text[:200]}")
    assert not controls, "\n".join(controls)


# Ids carried inside a JSON body field (the conversation scope). Most
# create a conversation in the caller's own record that stores the ids the
# caller typed, so the check is on content: nothing of record A may come back,
# reach a model, or be copied into record B. Episode and topic scopes are
# resolved at create (ownchart#101, #102): another record's Event or dossier
# is a 404 before any model call.
SCOPE_PROBES: list[Probe] = [
    Probe("POST", "/api/conversations", {"kind": "ask", "first_message": "probe",
                                         "scope": {"type": t, **fields}},
          allowed=allowed, control=False, covers=("body:scope",))
    for t, fields, allowed in (
        ("source", {"source_ids": ["{source_id}"]}, (201,)),
        ("topic", {"topic_slug": "{slug}"}, (404,)),
        ("episode", {"episode_id": "{episode_id}"}, (404,)),
        ("fact", {"anchor_fact_id": "{fact_id}"}, (201,)),
    )
]


async def test_ids_inside_conversation_scope_reach_no_record_a_data(
    scratch: Scratch, client: httpx.AsyncClient, model_tap: ModelTap
) -> None:
    world = await _seed(scratch)
    b = world.actors["b"]
    before = await _fingerprint(scratch, world)
    marker_only = RecordIds(record=world.a.record, marker=ALPHA_MARK,
                            ids={"shared_slug": SHARED_SLUG})
    failures: list[str] = []
    for probe in SCOPE_PROBES:
        sent = len(model_tap.requests)
        resp = await _send(client, probe.method, probe.path, b.headers(),
                           _body(probe, world.a.ids))
        tag = f"{probe.method} {probe.path} {probe.body['scope']['type']}"
        if resp.status_code not in probe.allowed:
            failures.append(f"{tag} -> {resp.status_code} {resp.text[:200]}")
        # A created conversation must get as far as the model, or the probe
        # tests nothing; a refused one must not reach it at all.
        expected_calls = 1 if probe.allowed == (201,) else 0
        if len(model_tap.requests) != sent + expected_calls:
            failures.append(f"{tag} made {len(model_tap.requests) - sent} model calls")
        if _leaks(resp, ALPHA_MARK):
            failures.append(f"{tag} leaked record A: {resp.text[:200]}")
    after = await _fingerprint(scratch, world)
    failures += [f"record A rows changed: {k}" for k in before if before[k] != after.get(k)]
    failures += [f"record A text sent to a model: {r}" for r in model_tap.leaked(ALPHA_MARK)]
    copies = await _copies_into(scratch, world.b, marker_only)
    failures += [f"copied into record B: {c}" for c in copies]
    assert not failures, "\n".join(failures)


# ---------------------------------------------------------------------------
# 4. List and search routes return only the caller's record


LISTS: list[tuple[str, dict[str, str] | None, bool]] = [
    # (path, params, B's own marker must appear)
    ("/api/auth/me", None, True),
    ("/api/sources", None, True),
    ("/api/facts", None, True),
    ("/api/facts", {"q": "knee"}, True),
    ("/api/topics", None, True),
    ("/api/topics/knee", None, True),
    ("/api/topics/knee/brief", None, True),
    ("/api/topics/knee/thread", None, False),
    ("/api/topics/knee/conversations", None, False),
    ("/api/timeline", {"from": "2020-01-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"}, False),
    ("/api/timeline/period", PERIOD, True),
    ("/api/timeline/notable-events", None, True),
    ("/api/discover", None, False),
    ("/api/dashboard", None, False),
    ("/api/account/data-map", None, False),
    ("/api/model-runs/receipts", None, False),
    ("/api/conversations", None, True),
    ("/api/episodes", None, True),
    ("/api/episodes/recent", None, True),
    ("/api/calendar/sources", None, True),
    ("/api/calendar/events", CAL_WINDOW, True),
    ("/api/calendar/google/credentials", None, True),
    ("/api/connectors", None, True),
    ("/api/exports", None, False),
    ("/api/invitations", None, False),
    ("/api/auto-export/tokens", None, True),
    ("/api/auto-export/config", None, False),
    ("/api/review/pattern-stats", None, False),
    ("/api/auth/device/tokens", None, True),
    ("/api/llm-providers/credentials", None, True),
    ("/api/healthkit/sync/cursors", None, False),
    ("/api/settings/effective", None, False),
]


async def test_lists_and_search_return_only_the_callers_record(
    scratch: Scratch, client: httpx.AsyncClient
) -> None:
    world = await _seed(scratch)
    b = world.actors["b"]
    failures: list[str] = []
    bearer = {"authorization": f"Bearer {b.device_token}"}
    for path, params, own in LISTS:
        headers = bearer if path.startswith("/api/healthkit/") else b.headers()
        resp = await client.get(path, headers=headers, params=params)
        if resp.status_code != 200:
            failures.append(f"GET {path} -> {resp.status_code} {resp.text[:160]}")
            continue
        if _leaks(resp, ALPHA_MARK):
            failures.append(f"GET {path} {params or ''} leaked record A")
        if own and not _has(resp, BRAVO_MARK):
            failures.append(f"GET {path} {params or ''} did not return B's own rows")
    # Admin-only catalog: refused for B, and it never shows A's runs.
    resp = await client.get("/api/audit/model-runs", headers=b.headers())
    if resp.status_code != 403 or _leaks(resp, ALPHA_MARK):
        failures.append(f"GET /api/audit/model-runs -> {resp.status_code}")
    assert not failures, "\n".join(failures)


# ---------------------------------------------------------------------------
# 5. Export content


async def test_export_contains_only_the_active_record(
    scratch: Scratch, client: httpx.AsyncClient
) -> None:
    world = await _seed(scratch)
    for side, mine, theirs in (("b", BRAVO_MARK, ALPHA_MARK), ("a", ALPHA_MARK, BRAVO_MARK)):
        actor = world.actors[side]
        r = await client.post("/api/exports", headers=actor.headers(),
                              json={"requested_format": "all"})
        assert r.status_code == 201, r.text
        job = r.json()
        assert job["status"] == "completed", job
        types = {f["file_type"] for f in job["files"]}
        assert types >= {"ownchart_json", "txt"}, types
        for file_type in sorted(types):
            d = await client.get(f"/api/exports/{job['id']}/download",
                                 headers=actor.headers(), params={"file_type": file_type})
            assert d.status_code == 200, (file_type, d.text[:200])
            assert mine in d.text, f"{side} export {file_type} is missing its own record"
            assert theirs not in d.text, f"{side} export {file_type} leaked the other record"
        # The other owner cannot fetch it, even knowing the id.
        other = world.actors["a" if side == "b" else "b"]
        d = await client.get(f"/api/exports/{job['id']}/download", headers=other.headers(),
                             params={"file_type": "txt"})
        assert d.status_code == 404, d.text


# ---------------------------------------------------------------------------
# 6. A6: source sensemaking reads topics from the source's record only


async def test_a6_source_sensemaking_topics_are_record_scoped(
    scratch: Scratch, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ownchart.llm import sensemaking as sm

    world = await _seed(scratch)
    async with scratch.sessions() as s:
        user_b = await s.get(User, world.actors["b"].user_id)
        assert user_b is not None
        user_b.phi_consent_granted = True
        await s.commit()

    # The statement itself, against real rows: only record B's topics.
    async with scratch.sessions() as s:
        names = [t.name for t in (await s.execute(sm.topics_for_record_stmt(world.b.record)))
                 .scalars().all()]
    assert names and all(BRAVO_MARK in n for n in names), names

    captured: list[dict[str, Any]] = []

    async def fake_call_with_tool(*_a: Any, **kw: Any) -> SimpleNamespace:
        captured.append(kw)
        return SimpleNamespace(model_run_id=None, error="captured", tool_input=None)

    monkeypatch.setattr(sm, "call_with_tool", fake_call_with_tool)
    r = await client.post(f"/api/sources/{world.b.ids['source_id']}/sensemake",
                          headers=world.actors["b"].headers())
    assert r.status_code < 500, r.text
    assert len(captured) == 1, (r.status_code, r.text)
    user_vars = captured[0]["user_vars"]
    # Both records hold a "knee" topic matching these facts; only B's may
    # reach the model.
    assert f"{BRAVO_MARK} Knee" in user_vars["topic_block"], user_vars["topic_block"]
    assert ALPHA_MARK not in json.dumps(user_vars), "record A text reached the model input"
    assert captured[0]["person_record_id"] == world.b.record


# ---------------------------------------------------------------------------
# 7. Within-record: one record's id in the other's sub-route params stays
# refused even when the caller is a member of both records.


async def test_member_of_both_records_cannot_cross_ids_between_them(
    scratch: Scratch, client: httpx.AsyncClient, model_tap: ModelTap
) -> None:
    """D (caregiver on A) also gets caregiver on B. With B active, A's ids
    must still be refused: membership in A does not make A's rows part of B."""
    world = await _seed(scratch)
    d = world.actors["d"]
    async with scratch.sessions() as s:
        s.add(Membership(user_id=d.user_id, person_record_id=world.b.record, role="caregiver",
                         created_at=NOW))
        await s.commit()
    # D legitimately belongs to A, so the two routes that act on the
    # record id itself (switch, invite) are not substitutions for D.
    skip = ("/api/auth/set-active-record", "/api/invitations")
    failures = await _substitute_record_a_ids(
        client, scratch, world, model_tap, d.headers(world.b.record), skip=skip,
    )
    assert not failures, "\n".join(failures)

    # Second pass with D's own rows on A: user-owned routes pass the user
    # check here, so a refusal can only come from the record check.
    own = await _seed_member_rows(scratch, d.user_id, world.a)
    as_d = World(
        a=RecordIds(record=world.a.record, marker=ALPHA_MARK, ids={**world.a.ids, **own}),
        b=world.b, x_record=world.x_record, actors=world.actors,
    )
    failures = await _substitute_record_a_ids(
        client, scratch, as_d, model_tap, d.headers(world.b.record), skip=skip,
    )
    assert not failures, "\n".join(failures)
    # Positive control: with A active, D reaches the same rows.
    for path in ("/api/conversations/{conv_id}", "/api/episodes/{episode_id}",
                 "/api/sensemaking/jobs/{job_id}", "/api/exports/{export_id}"):
        r = await client.get(_fill(path, as_d.a.ids), headers=d.headers(world.a.record))
        assert r.status_code == 200, (path, r.status_code, r.text[:200])


# ---------------------------------------------------------------------------
# 8. Episode Intelligence planner (ownchart#98): every fact, source and
# Event query is limited to the record the run is for. Both records hold
# the same-day "left knee arthroscopy" facts, the same keywords and here
# the same Event alias; record A also holds a later major procedure (what
# an unscoped "most recent" fallback would pick) and an Event and a
# clinical note that B created on A.

EI_SHARED_ALIAS = "shared visit"


async def _seed_ei_overlap(scratch: Scratch, world: World) -> None:
    a_user, b_user = world.actors["a"].user_id, world.actors["b"].user_id
    async with scratch.sessions() as s:
        event.listen(s.sync_session, "before_flush", _stamp_timestamps)
        for user_id, rec in ((a_user, world.a), (b_user, world.b)):
            s.add(Episode(
                user_id=user_id, person_record_id=rec.record,
                title=f"{rec.marker} shared visit event", aliases=[EI_SHARED_ALIAS],
                date_start=EVENT_DAY, primary_fact_id=uuid.UUID(rec.ids["fact_id"]),
            ))
        # B's own Event and note filed on record A (as if B were a member
        # of A): same user, wrong record.
        s.add(Episode(
            user_id=b_user, person_record_id=world.a.record,
            title=f"{ALPHA_MARK} b's event on a", aliases=[EI_SHARED_ALIAS, "b on a"],
            date_start=EVENT_DAY, primary_fact_id=uuid.UUID(world.a.ids["fact_id"]),
        ))
        s.add(SourceDocument(
            owner_user_id=b_user, person_record_id=world.a.record,
            source_type="clinical_note", original_filename=f"{ALPHA_MARK} note.rtf",
            source_label=f"{ALPHA_MARK} anesthesia note", storage_uri="/nonexistent/n.rtf",
            hash=secrets.token_hex(32), mime_type="text/rtf", acquired_at=EVENT_DAY,
            raw_metadata={"plaintext_excerpt": f"{ALPHA_MARK} anesthesiologist"},
        ))
        s.add(ExtractedFact(
            person_record_id=world.a.record, fact_type="procedure",
            label=f"{ALPHA_MARK} hip arthroscopy", date_start=EVENT_DAY + timedelta(days=9),
            extraction_method="fhir_r4", evidence_anchor_ids=[], significance="major_procedure",
            review_state="needs_review",
        ))
        s.add(ExtractedFact(
            person_record_id=world.a.record, fact_type="observation",
            label="Resting heart rate: 55 count/min", date_start=EVENT_DAY + timedelta(days=2),
            extraction_method="native_healthkit", evidence_anchor_ids=[],
            significance="minor", review_state="needs_review",
        ))
        await s.commit()


async def test_ei_planner_reads_only_the_runs_record(
    scratch: Scratch, client: httpx.AsyncClient, model_tap: ModelTap
) -> None:
    from ownchart.canonical.episode_intelligence import plan_episode_intelligence

    world = await _seed(scratch)
    await _seed_ei_overlap(scratch, world)
    b_user = world.actors["b"].user_id
    async with scratch.sessions() as s:
        b_fact_ids = {str(i) for i in (await s.execute(
            text("SELECT id FROM extracted_facts WHERE person_record_id = :r"),
            {"r": world.b.record},
        )).scalars().all()}
    assert b_fact_ids

    now = EVENT_DAY + timedelta(days=12)
    modes: dict[str, dict[str, Any]] = {
        "fact_id": {"fact_id": uuid.UUID(world.b.ids["fact_id"])},
        "episode_id": {"episode_id": uuid.UUID(world.b.ids["episode_id"])},
        "alias": {"natural_language": f"how did my {EI_SHARED_ALIAS} go"},
        "keyword": {"natural_language": "tell me about my arthroscopy"},
        "absolute_date": {"natural_language": "what happened on June 1 2024"},
        "relative_window": {"natural_language": "my surgery 12 days ago"},
        "fallback": {"natural_language": "hello there"},
    }
    failures: list[str] = []
    for mode, kw in modes.items():
        async with scratch.sessions() as s:
            payload = await plan_episode_intelligence(
                s, person_record_id=world.b.record, user_id=b_user, now=now, **kw,
            )
        if payload is None:
            failures.append(f"{mode}: no plan for record B")
            continue
        dumped = json.dumps(payload, default=str)
        if ALPHA_MARK in dumped:
            failures.append(f"{mode}: record A in B's plan: {dumped[:300]}")
        if BRAVO_MARK not in dumped:
            failures.append(f"{mode}: B's own evidence missing")
        stray = {m for m in re.findall(r'"fact_id": "([0-9a-f-]{36})"', dumped)} - b_fact_ids
        if stray:
            failures.append(f"{mode}: facts from outside record B: {stray}")
        counts = [w["wearable_fact_count"] for w in payload["body_response"]["windows"]]
        if any(counts):
            failures.append(f"{mode}: record A wearables counted for B: {counts}")

    # Record A's ids, handed straight to the planner for record B.
    for kw in ({"fact_id": uuid.UUID(world.a.ids["fact_id"])},
               {"episode_id": uuid.UUID(world.a.ids["episode_id"])},
               {"natural_language": "what about b on a"}):
        async with scratch.sessions() as s:
            payload = await plan_episode_intelligence(
                s, person_record_id=world.b.record, user_id=b_user, now=now, **kw,
            )
        if payload is not None and ALPHA_MARK in json.dumps(payload, default=str):
            failures.append(f"{kw}: record A reached B's plan")
        if payload is not None and "fact_id" in kw:
            failures.append(f"{kw}: record A fact anchored a record B plan")
        if payload is not None and "episode_id" in kw:
            failures.append(f"{kw}: record A Event anchored a record B plan")

    # The route, end to end: B's question on B's record reaches the model
    # with B's evidence and none of A's.
    sent = len(model_tap.requests)
    r = await client.post(
        "/api/episodes/intelligence",
        json={"natural_language": f"how did my {EI_SHARED_ALIAS} go"},
        headers=world.actors["b"].headers(world.b.record),
    )
    if r.status_code >= 500 or ALPHA_MARK in r.text:
        failures.append(f"route: {r.status_code} {r.text[:300]}")
    if len(model_tap.requests) != sent + 1:
        failures.append(f"route made {len(model_tap.requests) - sent} model calls")
    failures += [f"record A text sent to a model: {x}" for x in model_tap.leaked(ALPHA_MARK)]
    assert not failures, "\n".join(failures)


# ---------------------------------------------------------------------------
# 8. HealthKit deletion tombstones (ownchart#50)
#
# Facts go in through the real /sync route with each member's own device
# token, so the deletion route is checked against the rows /sync really
# writes. Record A and record B both hold a sample with the same key.

HK_BODY_MASS = "HKQuantityTypeIdentifierBodyMass"
HK_RESTING_HR = "HKQuantityTypeIdentifierRestingHeartRate"
HK_UNITS = {HK_BODY_MASS: "kg", HK_RESTING_HR: "count/min"}
HK_SHARED_KEY = "6f1c2c4e-0b8e-4d55-9a1e-shared000001"


async def _device_bearer(scratch: Scratch, user_id: uuid.UUID, record: uuid.UUID
                         ) -> dict[str, str]:
    raw = secrets.token_urlsafe(32)
    async with scratch.sessions() as s:
        event.listen(s.sync_session, "before_flush", _stamp_timestamps)
        s.add(DeviceToken(user_id=user_id, name="hk bearer",
                          hashed_token=hashlib.sha256(raw.encode()).hexdigest()))
        await s.commit()
    return {"authorization": f"Bearer {raw}", HEADER_PERSON_RECORD: str(record)}


def _hk_sample(key: str, day: int, **extra: Any) -> dict[str, Any]:
    start = EVENT_DAY + timedelta(days=day)
    return {"client_sample_key": key, "start_at": start.isoformat(),
            "end_at": (start + timedelta(minutes=30)).isoformat(), **extra}


async def _hk_sync(client: httpx.AsyncClient, headers: dict[str, str], identifier: str,
                   samples: list[dict[str, Any]]) -> dict[str, Any]:
    r = await client.post("/api/healthkit/sync", headers=headers, json={
        "device_id": "probe-device", "identifier": identifier, "strategy": "raw",
        "unit": HK_UNITS.get(identifier), "samples": samples,
    })
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _hk_delete(client: httpx.AsyncClient, headers: dict[str, str], keys: list[str],
                     identifier: str = HK_BODY_MASS) -> httpx.Response:
    return await client.post("/api/healthkit/sync/deletions", headers=headers,
                             json={"identifier": identifier, "client_sample_keys": keys})


async def _hk_state(scratch: Scratch, record: uuid.UUID) -> dict[str, tuple[str, bool]]:
    async with scratch.engine.connect() as conn:
        rows = await conn.execute(text(
            "SELECT client_sample_key, review_state, "
            "coalesce(raw_metadata ? 'tombstone', false) FROM extracted_facts "
            "WHERE person_record_id = :r AND client_sample_key IS NOT NULL"
        ), {"r": record})
        return {str(k): (str(st), bool(t)) for k, st, t in rows}


async def test_healthkit_deletions_tombstone_only_the_callers_healthkit_samples(
    scratch: Scratch, client: httpx.AsyncClient
) -> None:
    world = await _seed(scratch)
    a, b, c, d, e = (world.actors[k] for k in "abcde")
    rec_a, rec_b = world.a.record, world.b.record
    a_dev = await _device_bearer(scratch, a.user_id, rec_a)
    b_dev = await _device_bearer(scratch, b.user_id, rec_b)

    await _hk_sync(client, a_dev, HK_BODY_MASS, [
        _hk_sample(HK_SHARED_KEY, 1, value=80.0),
        _hk_sample("a-mass-2", 2, value=81.0),
        _hk_sample("a-mass-3", 3, value=82.0),
        _hk_sample("a-mass-4", 5, value=83.0),
    ])
    await _hk_sync(client, a_dev, "HKWorkoutType", [_hk_sample(
        "a-workout-1", 4, workout_activity_type="running", duration_s=1800,
        source={"name": "Apple Watch"},
    )])
    await _hk_sync(client, b_dev, HK_BODY_MASS, [_hk_sample(HK_SHARED_KEY, 1, value=70.0)])
    async with scratch.engine.begin() as conn:
        # A clinical (PDF/FHIR) fact on A that carries a guessable key and,
        # appended to its anchors, record B's HealthKit anchor; and a daily
        # aggregate: none of them came from a deleted HealthKit sample on A.
        b_anchor = (await conn.execute(text(
            "SELECT evidence_anchor_ids[1] FROM extracted_facts "
            "WHERE person_record_id = :r AND client_sample_key = :k"
        ), {"r": rec_b, "k": HK_SHARED_KEY})).scalar_one()
        await conn.execute(text(
            "UPDATE extracted_facts SET client_sample_key = 'a-pdf-key', "
            "evidence_anchor_ids = evidence_anchor_ids || CAST(:b AS uuid) WHERE id = :f"
        ), {"f": world.a.ids["fact_id"], "b": b_anchor})
        # A workout synced before the workout lane (2026-05-18): generic
        # sample anchor, hkquantitytype HKWorkoutType.
        await conn.execute(text(
            "UPDATE extracted_facts SET client_sample_key = 'a-legacy-workout', "
            "coded_concepts = '{\"hkquantitytype\": [\"HKWorkoutType\"]}' "
            "WHERE person_record_id = :r AND client_sample_key = 'a-mass-4'"
        ), {"r": rec_a})
        await conn.execute(text(
            "UPDATE extracted_facts SET date_precision = 'day' "
            "WHERE person_record_id = :r AND client_sample_key = 'a-mass-3'"
        ), {"r": rec_a})
    a_before = await _hk_state(scratch, rec_a)
    assert all(st != "rejected" for st, _ in a_before.values()), a_before

    # B deletes the shared key on B's own record: B's row only.
    r = await _hk_delete(client, b_dev, [HK_SHARED_KEY, HK_SHARED_KEY])
    assert r.status_code == 200, r.text
    assert r.json() == {"tombstoned": 1, "accepted": 1, "deduplicated": 0}
    assert (await _hk_state(scratch, rec_b))[HK_SHARED_KEY] == ("rejected", True)
    assert await _hk_state(scratch, rec_a) == a_before

    # B naming record A, viewer C, revoked E: refused, nothing written.
    before = await _fingerprint(scratch, world)
    for label, headers, want in (
        ("B bearer+header A", {**b_dev, HEADER_PERSON_RECORD: str(rec_a)}, 403),
        ("B cookie+header A", b.headers(rec_a), 403),
        ("viewer C", c.headers(rec_a), 403),
        ("revoked E", e.headers(rec_a), 403),
        ("anonymous", {HEADER_PERSON_RECORD: str(rec_a)}, 401),
    ):
        r = await _hk_delete(client, headers, [HK_SHARED_KEY, "a-mass-2"])
        assert r.status_code == want, (label, r.status_code, r.text)
    assert await _fingerprint(scratch, world) == before

    # Non-HealthKit and aggregate rows on A cannot be reached by key, nor
    # can a workout through another identifier.
    r = await _hk_delete(client, a_dev, ["a-pdf-key", "a-mass-3", "a-workout-1", "nope"])
    assert r.status_code == 200, r.text
    assert r.json() == {"tombstoned": 0, "accepted": 0, "deduplicated": 4}
    r = await _hk_delete(client, a_dev, ["a-mass-2"], identifier="HKWorkoutType")
    assert r.json()["tombstoned"] == 0
    assert await _hk_state(scratch, rec_a) == a_before

    # Caregiver D on A, by web session: tombstones, then a repeat is a no-op.
    r = await _hk_delete(client, d.headers(rec_a), [HK_SHARED_KEY, "a-mass-2"])
    assert r.status_code == 200, r.text
    assert r.json() == {"tombstoned": 2, "accepted": 2, "deduplicated": 0}
    r = await _hk_delete(client, a_dev, [HK_SHARED_KEY, "a-mass-2"])
    assert r.json() == {"tombstoned": 0, "accepted": 0, "deduplicated": 2}
    # Two identical requests at once tombstone each fact once between them.
    pair = await asyncio.gather(*(
        _hk_delete(client, h, ["a-workout-1", "a-legacy-workout"], identifier="HKWorkoutType")
        for h in (a_dev, d.headers(rec_a))
    ))
    assert sorted(x.json()["tombstoned"] for x in pair) in ([0, 2], [1, 1]), [
        x.text for x in pair]

    after = await _hk_state(scratch, rec_a)
    assert after[HK_SHARED_KEY] == ("rejected", True)
    assert after["a-mass-2"] == ("rejected", True)
    assert after["a-workout-1"] == ("rejected", True)
    assert after["a-legacy-workout"] == ("rejected", True)
    assert after["a-pdf-key"] == a_before["a-pdf-key"]
    assert after["a-mass-3"] == a_before["a-mass-3"]

    # A replayed /sync of a tombstoned key dedupes and stays tombstoned.
    out = await _hk_sync(client, a_dev, HK_BODY_MASS, [_hk_sample("a-mass-2", 2, value=81.0)])
    assert (out["accepted"], out["deduplicated"]) == (0, 1)
    assert (await _hk_state(scratch, rec_a))["a-mass-2"] == ("rejected", True)

    # The row, its anchor and its source stay; the stamp holds no PHI.
    async with scratch.engine.connect() as conn:
        meta, anchors = (await conn.execute(text(
            "SELECT raw_metadata->'tombstone', cardinality(evidence_anchor_ids) "
            "FROM extracted_facts WHERE person_record_id = :r AND client_sample_key = 'a-mass-2'"
        ), {"r": rec_a})).one()
        audits = (await conn.execute(text(
            "SELECT person_record_id, user_id, subject_id, detail FROM audit_events "
            "WHERE event_type = 'healthkit_samples_tombstoned' ORDER BY created_at"
        ))).all()
    assert anchors == 1
    assert set(meta) == {"reason", "at", "identifier", "by_user_id",
                         "previous_review_state"}
    assert meta["previous_review_state"] == "confirmed"
    assert meta["reason"] == "healthkit_deletion" and meta["identifier"] == HK_BODY_MASS
    assert meta["by_user_id"] == str(d.user_id)
    assert [(x[0], x[1], x[2]) for x in audits[:2]] == [
        (rec_b, b.user_id, HK_BODY_MASS),
        (rec_a, d.user_id, HK_BODY_MASS),
    ]
    assert [(x[0], x[2]) for x in audits[2:]] in (
        [(rec_a, "HKWorkoutType")], [(rec_a, "HKWorkoutType")] * 2)
    async with scratch.engine.connect() as conn:
        workout_meta = (await conn.execute(text(
            "SELECT raw_metadata FROM extracted_facts "
            "WHERE person_record_id = :r AND client_sample_key = 'a-workout-1'"
        ), {"r": rec_a})).scalar_one()
    assert "healthkit" in workout_meta and "tombstone" in workout_meta

    # The patient re-confirms a tombstoned fact; a repeated deletion keeps
    # the patient's decision.
    async with scratch.engine.begin() as conn:
        await conn.execute(text(
            "UPDATE extracted_facts SET review_state = 'confirmed' "
            "WHERE person_record_id = :r AND client_sample_key = 'a-mass-2'"
        ), {"r": rec_a})
    r = await _hk_delete(client, a_dev, ["a-mass-2"])
    assert r.json()["tombstoned"] == 0
    assert (await _hk_state(scratch, rec_a))["a-mass-2"] == ("confirmed", True)
    for x in audits:
        assert set(x[3]) == {"identifier", "tombstoned", "requested"}
        assert ALPHA_MARK not in json.dumps(x[3]) and BRAVO_MARK not in json.dumps(x[3])

    # Batch bounds.
    r = await _hk_delete(client, a_dev, [])
    assert r.json() == {"tombstoned": 0, "accepted": 0, "deduplicated": 0}
    r = await _hk_delete(client, a_dev, [f"k{i}" for i in range(5001)])
    assert r.status_code == 413, r.text
    r = await _hk_delete(client, a_dev, ["x" * 129])
    assert r.status_code == 422, r.text
    r = await _hk_delete(client, a_dev, ["k"], identifier="HKNotAType")
    assert r.status_code == 400, r.text


async def test_healthkit_tombstones_leave_the_read_paths(
    scratch: Scratch, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ownchart.canonical.episode_intelligence import _facts_in_window
    from ownchart.retrieval.wearable_summary import summarize_wearable_window

    world = await _seed(scratch)
    a = world.actors["a"]
    rec_a = world.a.record
    a_dev = await _device_bearer(scratch, a.user_id, rec_a)
    await _hk_sync(client, a_dev, HK_RESTING_HR, [
        _hk_sample("keep-1", 1, value=55.0), _hk_sample("gone-1", 2, value=95.0),
    ])
    lo, hi = EVENT_DAY, EVENT_DAY + timedelta(days=5)

    async def wearable_rows() -> tuple[int, float | None]:
        async with scratch.sessions() as s:
            summaries, _ = await summarize_wearable_window(
                s, person_record_id=rec_a, time_min=lo, time_max=hi)
        rows = [x for x in summaries if x.metric == "resting_heart_rate"]
        return sum(x.row_count for x in rows), max((x.max or 0.0 for x in rows), default=None)

    async def ei_keys() -> set[str | None]:
        async with scratch.sessions() as s:
            facts = await _facts_in_window(s, lo, hi, person_record_id=rec_a,
                                           wearable_only=True)
        return {f.client_sample_key for f in facts}

    async def period_count() -> int:
        r = await client.get("/api/timeline/period", headers=a.headers(rec_a), params={
            "start": lo.isoformat(), "end": hi.isoformat()})
        assert r.status_code == 200, r.text
        return int(r.json()["wearable_summary"]["fact_count"])

    from ownchart.llm import sensemaking as sm

    captured: list[dict[str, Any]] = []

    async def fake_call_with_tool(*_a: Any, **kw: Any) -> SimpleNamespace:
        captured.append(kw)
        return SimpleNamespace(model_run_id=None, error="captured", tool_input=None)

    monkeypatch.setattr(sm, "call_with_tool", fake_call_with_tool)
    async with scratch.engine.connect() as conn:
        gone_source = (await conn.execute(text(
            "SELECT ea.source_document_id FROM extracted_facts f "
            "JOIN evidence_anchors ea ON ea.id = f.evidence_anchor_ids[1] "
            "WHERE f.person_record_id = :r AND f.client_sample_key = 'gone-1'"
        ), {"r": rec_a})).scalar_one()

    async def sensemade_facts() -> str:
        r = await client.post(f"/api/sources/{gone_source}/sensemake",
                              headers=a.headers(rec_a))
        assert r.status_code < 500, r.text
        return json.dumps(captured[-1]["user_vars"])

    assert await ei_keys() == {"keep-1", "gone-1"}
    assert await period_count() == 2
    assert await wearable_rows() == (2, 95.0)
    assert "95.00" in await sensemade_facts()

    r = await _hk_delete(client, a_dev, ["gone-1"], identifier=HK_RESTING_HR)
    assert r.json()["tombstoned"] == 1

    assert await ei_keys() == {"keep-1"}
    assert await period_count() == 1
    assert await wearable_rows() == (1, 55.0)
    assert "95.00" not in await sensemade_facts()
