"""The Google Calendar worker stops for users who lost write access (#136).

The credential was minted while its user had caregiver+ access to the
record. A revoked or downgraded membership, a disabled user, a
disconnected record, or a source bound to another record must stop the
sync before any token is decrypted or Google is called, and again before
events are written if access changed during the Google round trips.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from ownchart.models.calendar_oauth_credential import CalendarOAuthCredential
from ownchart.models.calendar_source import CalendarSource
from ownchart.models.user import User
from ownchart.workers import google_calendar_sync as gcs

RID = uuid.uuid4()
UID = uuid.uuid4()


def _source(record_id: uuid.UUID = RID) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(), person_record_id=record_id, adapter_type="google_calendar",
        oauth_credential_id=uuid.uuid4(), privacy_mode="full", history_window_back="90d",
        external_id="primary",
    )


def _cred(record_id: uuid.UUID = RID, status: str = "connected") -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(), user_id=UID, person_record_id=record_id, status=status,
        refresh_token_enc=b"r", access_token_enc=b"a",
        access_token_expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


class _DB:
    def __init__(self, objs: dict[type, Any]) -> None:
        self.objs = objs
        self.executed: list[Any] = []
        self.commits = 0

    async def get(self, model: type, _pk: Any) -> Any:
        return self.objs.get(model)

    async def execute(self, stmt: Any) -> None:
        self.executed.append(stmt)

    async def commit(self) -> None:
        self.commits += 1

    async def __aenter__(self) -> _DB:
        return self

    async def __aexit__(self, *_a: Any) -> None:
        return None


def _wire(
    monkeypatch: pytest.MonkeyPatch, dbs: list[_DB], *, membership: Any = True,
) -> dict[str, int]:
    calls = {"decrypt": 0, "google": 0}
    it = iter(dbs)
    monkeypatch.setattr(gcs, "SessionLocal", lambda: next(it))

    async def _membership(_db: Any, **_k: Any) -> Any:
        m = membership() if callable(membership) else membership
        return SimpleNamespace(role="caregiver") if m else None

    def _decrypt(_b: bytes) -> str:
        calls["decrypt"] += 1
        return "tok"

    async def _list_events(**_k: Any) -> Any:
        calls["google"] += 1
        return [], None

    async def _refresh(**_k: Any) -> Any:
        calls["google"] += 1
        raise AssertionError("refresh should not be needed")

    monkeypatch.setattr(gcs, "active_write_membership", _membership)
    monkeypatch.setattr(gcs, "decrypt_str", _decrypt)
    monkeypatch.setattr(gcs, "list_events", _list_events)
    monkeypatch.setattr(gcs, "refresh_access_token", _refresh)
    return calls


def _first_db(src: Any, cred: Any, user: Any) -> _DB:
    return _DB({CalendarSource: src, CalendarOAuthCredential: cred, User: user})


@pytest.mark.parametrize(
    "case", ["revoked_membership", "disabled_user", "missing_user", "other_record"],
)
async def test_sync_refused_before_tokens_or_google(
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    src = _source()
    cred = _cred(record_id=uuid.uuid4() if case == "other_record" else RID)
    user = None if case == "missing_user" else SimpleNamespace(
        disabled=(case == "disabled_user"),
    )
    db = _first_db(src, cred, user)
    calls = _wire(monkeypatch, [db], membership=(case != "revoked_membership"))
    out = await gcs.sync_google_calendar_source({}, str(src.id))
    assert out == {"error": "access_revoked"}
    assert calls == {"decrypt": 0, "google": 0}
    assert db.executed == [] and db.commits == 0


async def test_active_write_membership_is_the_record_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker reuses core/record_access.py, which already refuses
    viewers, revoked memberships and disconnected records."""
    seen: list[dict[str, Any]] = []

    async def _membership(_db: Any, **kw: Any) -> Any:
        seen.append(kw)
        return None

    monkeypatch.setattr(gcs, "active_write_membership", _membership)
    db = _DB({User: SimpleNamespace(disabled=False)})
    assert await gcs._credential_owner_may_write(db, _cred(), RID) is False
    assert seen == [{"user_id": UID, "person_record_id": RID}]


async def test_sync_runs_when_access_is_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    src, cred = _source(), _cred()
    user = SimpleNamespace(disabled=False)
    first = _first_db(src, cred, user)
    upsert = _DB({CalendarOAuthCredential: cred, User: user})
    calls = _wire(monkeypatch, [first, upsert])
    out = await gcs.sync_google_calendar_source({}, str(src.id))
    assert out == {"accepted": 0, "tombstoned": 0}
    assert calls["google"] == 1
    assert upsert.commits == 1


async def test_access_lost_during_google_fetch_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src, cred = _source(), _cred()
    user = SimpleNamespace(disabled=False)
    first = _first_db(src, cred, user)
    upsert = _DB({CalendarOAuthCredential: cred, User: user})
    answers = iter([True, False])  # allowed at start, revoked by the upsert
    calls = _wire(monkeypatch, [first, upsert], membership=lambda: next(answers))
    out = await gcs.sync_google_calendar_source({}, str(src.id))
    assert out == {"error": "access_revoked"}
    assert calls["google"] == 1
    assert upsert.executed == [] and upsert.commits == 0
