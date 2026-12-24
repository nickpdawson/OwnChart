"""Owner-only record member list and revoke (ownchart#117).

  GET    /api/invitations/records/{record_id}/members
  DELETE /api/invitations/records/{record_id}/members/{membership_id}

The route DB is faked: each `execute` returns the next queued result, so
these tests pin the authorization decisions, the last-owner and self
guards, the audit event and the row lock. The live cross-record probes are
in test_cross_record_authz_pg.py.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient

from ownchart.models.audit_event import AuditEvent
from ownchart.models.membership import Membership
from ownchart.models.user import User
from ownchart.tests.conftest import authed_client

NOW = datetime.now(UTC)


class _Result:
    def __init__(self, rows: list[Any], rowcount: int = 0) -> None:
        self._rows = rows
        self.rowcount = rowcount

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalars(self) -> _Result:
        return self

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class _Session:
    def __init__(self, results: list[Any], record: Any = None) -> None:
        self._results = list(results)
        self.record = record
        self.statements: list[Any] = []
        self.added: list[Any] = []
        self.commits = 0

    async def execute(self, stmt: Any, *_a: Any, **_k: Any) -> _Result:
        self.statements.append(stmt)
        nxt = self._results.pop(0) if self._results else []
        return nxt if isinstance(nxt, _Result) else _Result(nxt)

    async def get(self, _model: Any, _pk: Any) -> Any:
        return self.record

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1


def _client(app: Any, session: _Session, user_id: uuid.UUID) -> TestClient:
    from ownchart.core.db import get_session

    async def _db() -> Any:
        yield session

    c = authed_client(app, user_id=user_id)
    app.dependency_overrides[get_session] = _db
    return c


def _m(user_id: uuid.UUID, record_id: uuid.UUID, role: str, **kw: Any) -> Membership:
    return Membership(
        id=uuid.uuid4(), user_id=user_id, person_record_id=record_id, role=role,
        created_at=kw.pop("created_at", NOW), **kw,
    )


def _u(user_id: uuid.UUID, email: str, name: str | None = None) -> User:
    return User(id=user_id, email=email, password_hash="x", display_name=name)


def _url(rid: uuid.UUID, mid: uuid.UUID | None = None) -> str:
    base = f"/api/invitations/records/{rid}/members"
    return f"{base}/{mid}" if mid else base


# ---------------------------------------------------------------------------
# List


def test_list_refused_for_non_owner(app_fixture: Any) -> None:
    me, rid = uuid.uuid4(), uuid.uuid4()
    sess = _Session([[]])  # _user_owns_record finds no owner membership
    r = _client(app_fixture, sess, me).get(_url(rid))
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "not_owner_of_record"
    assert len(sess.statements) == 1


def test_list_returns_active_members_owners_first(app_fixture: Any) -> None:
    me, other, viewer = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rid = uuid.uuid4()
    mine = _m(me, rid, "owner", created_at=NOW - timedelta(days=9))
    v = _m(viewer, rid, "viewer", created_at=NOW - timedelta(days=8))
    accepted = NOW - timedelta(days=2)
    co = _m(other, rid, "owner", created_at=NOW - timedelta(days=3), accepted_at=accepted)
    sess = _Session([
        [mine],
        [(mine, _u(me, "me@example.com")), (v, _u(viewer, "v@example.com")),
         (co, _u(other, "co@example.com", "Co Owner"))],
    ])
    r = _client(app_fixture, sess, me).get(_url(rid))
    assert r.status_code == 200, r.text
    body = r.json()
    assert [m["role"] for m in body] == ["owner", "owner", "viewer"]
    assert [m["email"] for m in body] == ["me@example.com", "co@example.com", "v@example.com"]
    assert [m["is_self"] for m in body] == [True, False, False]
    assert [m["is_record_subject"] for m in body] == [False, False, False]
    assert body[1]["display_name"] == "Co Owner"
    assert body[1]["id"] == str(co.id)
    assert datetime.fromisoformat(body[1]["granted_at"]) == accepted
    sql = str(sess.statements[1].compile(compile_kwargs={"literal_binds": True}))
    assert "revoked_at IS NULL" in sql


# ---------------------------------------------------------------------------
# Revoke


def test_revoke_caregiver_sets_revoked_at_and_audits(app_fixture: Any) -> None:
    me, cg, rid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    mine, target = _m(me, rid, "owner"), _m(cg, rid, "caregiver")
    sess = _Session([[mine, target], _Result([], rowcount=2)])
    r = _client(app_fixture, sess, me).delete(_url(rid, target.id))
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "id": str(target.id), "status": "revoked"}
    assert target.revoked_at is not None
    assert mine.revoked_at is None
    assert sess.commits == 1
    [audit] = [a for a in sess.added if isinstance(a, AuditEvent)]
    assert audit.event_type == "membership_revoked"
    assert audit.user_id == me and audit.person_record_id == rid
    assert audit.subject_type == "membership" and audit.subject_id == str(target.id)
    assert audit.detail == {
        "revoked_user_id": str(cg), "role": "caregiver", "invitations_revoked": 2,
    }
    # Locked, so concurrent revokes cannot both pass the last-owner check.
    sql = str(sess.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "FOR UPDATE" in sql
    assert "revoked_at IS NULL" in sql
    # The member's pending invites for this record die with the membership.
    inv = sess.statements[1]
    inv_sql = str(inv.compile(compile_kwargs={"literal_binds": True}))
    assert inv_sql.startswith("UPDATE invitations")
    assert f"created_by_user_id = '{cg.hex}'" in inv_sql.replace("-", "")
    assert f"target_person_record_id = '{rid.hex}'" in inv_sql.replace("-", "")
    assert "accepted_at IS NULL" in inv_sql and "revoked_at IS NULL" in inv_sql


def test_revoke_co_owner_allowed_when_another_owner_remains(app_fixture: Any) -> None:
    me, co, rid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    mine, target = _m(me, rid, "owner"), _m(co, rid, "owner")
    sess = _Session([[mine, target]])
    r = _client(app_fixture, sess, me).delete(_url(rid, target.id))
    assert r.status_code == 200, r.text
    assert target.revoked_at is not None


def _record(rid: uuid.UUID, creator: uuid.UUID, is_self: bool) -> Any:
    from ownchart.models.person_record import PersonRecord

    return PersonRecord(
        id=rid, display_name="R", is_self=is_self, created_by_user_id=creator,
        created_at=NOW, updated_at=NOW,
    )


def test_patient_cannot_be_removed_from_their_own_record(app_fixture: Any) -> None:
    me, patient, rid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    mine, target = _m(me, rid, "owner"), _m(patient, rid, "owner")
    sess = _Session([[mine, target]], record=_record(rid, patient, is_self=True))
    r = _client(app_fixture, sess, me).delete(_url(rid, target.id))
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "record_subject_protected"
    assert target.revoked_at is None and sess.commits == 0 and sess.added == []


def test_creator_of_someone_elses_record_can_be_removed(app_fixture: Any) -> None:
    # A record for Mom created by a caregiver-owner is not that owner's
    # own record; a co-owner may remove them.
    me, creator, rid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    mine, target = _m(me, rid, "owner"), _m(creator, rid, "owner")
    sess = _Session([[mine, target]], record=_record(rid, creator, is_self=False))
    r = _client(app_fixture, sess, me).delete(_url(rid, target.id))
    assert r.status_code == 200, r.text


def test_list_flags_the_record_subject(app_fixture: Any) -> None:
    me, patient, rid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    mine, pm = _m(me, rid, "owner"), _m(patient, rid, "owner")
    sess = _Session(
        [[mine], [(pm, _u(patient, "p@example.com")), (mine, _u(me, "me@example.com"))]],
        record=_record(rid, patient, is_self=True),
    )
    body = _client(app_fixture, sess, me).get(_url(rid)).json()
    flags = {m["email"]: m["is_record_subject"] for m in body}
    assert flags == {"p@example.com": True, "me@example.com": False}


def test_revoke_refused_for_non_owner(app_fixture: Any) -> None:
    me, owner, rid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    mine, theirs = _m(me, rid, "caregiver"), _m(owner, rid, "owner")
    sess = _Session([[mine, theirs]])
    r = _client(app_fixture, sess, me).delete(_url(rid, theirs.id))
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "not_owner_of_record"
    assert theirs.revoked_at is None and sess.commits == 0 and sess.added == []


def test_revoke_unknown_or_other_record_membership_is_404(app_fixture: Any) -> None:
    me, rid = uuid.uuid4(), uuid.uuid4()
    sess = _Session([[_m(me, rid, "owner")]])
    r = _client(app_fixture, sess, me).delete(_url(rid, uuid.uuid4()))
    assert r.status_code == 404, r.text
    assert r.json()["detail"]["code"] == "membership_not_found"
    assert sess.commits == 0


def test_revoke_self_refused(app_fixture: Any) -> None:
    me, co, rid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    mine = _m(me, rid, "owner")
    sess = _Session([[mine, _m(co, rid, "owner")]])
    r = _client(app_fixture, sess, me).delete(_url(rid, mine.id))
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "cannot_revoke_self"
    assert mine.revoked_at is None and sess.commits == 0


def test_revoke_last_owner_refused(app_fixture: Any) -> None:
    # A sole owner targeting their own membership hits the last-owner
    # guard first, which is the more useful answer.
    me, viewer, rid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    mine = _m(me, rid, "owner")
    sess = _Session([[mine, _m(viewer, rid, "viewer")]])
    r = _client(app_fixture, sess, me).delete(_url(rid, mine.id))
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "last_owner"
    assert mine.revoked_at is None and sess.commits == 0 and sess.added == []


def test_member_routes_use_auth_context() -> None:
    """Both routes resolve an active record through get_auth_context, so a
    revoked or membership-less caller is refused before the handler runs."""
    from ownchart.core.auth_context import get_auth_context
    from ownchart.main import app
    from ownchart.tests.conftest import iter_api_routes

    paths = {
        "/api/invitations/records/{record_id}/members",
        "/api/invitations/records/{record_id}/members/{membership_id}",
    }
    seen = set()
    walk: Any = iter_api_routes
    for path, route in walk(app):
        if path in paths:
            deps = [d.call for d in route.dependant.dependencies]
            assert get_auth_context in deps, path
            seen.add(path)
    assert seen == paths
