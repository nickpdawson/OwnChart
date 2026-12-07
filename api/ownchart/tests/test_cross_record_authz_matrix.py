"""Coverage contract for the cross-record authorization matrix (ownchart#27).

test_cross_record_authz_pg.py runs the matrix against live Postgres, in CI's
alembic-check job only. This file runs everywhere, with no database, and
fails when a route lands that the matrix does not know about:

  * every /api route resolves an active record (get_auth_context), is an
    instance-admin route, or is listed in NOT_RECORD_SCOPED with the reason
    it holds no record data;
  * every record-scoped route that takes an id in its path has an ID
    substitution probe in the live matrix, or is listed in NOT_PROBED with
    the reason;
  * every id-like body or query field on a record-scoped route (a name
    ending in _id, _ids or slug) is filled by some probe, or is listed in
    FIELDS_NOT_PROBED with the reason;
  * the two routes fixed under #27 check the record before doing any work.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.routing import APIRoute

from ownchart.core.auth_context import get_auth_context
from ownchart.routes import episodes as episodes_routes
from ownchart.routes import sensemaking as sensemaking_routes
from ownchart.tests.test_cross_record_authz_pg import (
    PROBES,
    SCOPE_PROBES,
    RouteInfo,
    _api_routes,
    _walk,
    route_inventory,
)

# (method, path) -> why the route has no active record.
NOT_RECORD_SCOPED: dict[tuple[str, str], str] = {
    ("GET", "/healthz"): "liveness, no auth",
    ("GET", "/readyz"): "readiness, no auth",
    ("POST", "/api/auth/register"): "creates an account",
    ("POST", "/api/auth/login"): "creates a session",
    ("POST", "/api/auth/logout"): "ends a session",
    ("GET", "/api/auth/me"): "caller's own account and memberships",
    ("POST", "/api/auth/set-active-record"): "checks membership itself; probed in the matrix",
    ("POST", "/api/auth/password"): "caller's own password",
    ("DELETE", "/api/account"): "caller's own account",
    ("POST", "/api/auth/device/pair"): "pairs a device to the caller",
    ("GET", "/api/auth/device/tokens"): "caller's own devices",
    ("DELETE", "/api/auth/device/tokens/{token_id}"): "caller's own devices; probed",
    ("POST", "/api/auth/password/reset-request"): "unauthenticated reset flow",
    ("POST", "/api/auth/password/reset"): "unauthenticated reset flow",
    ("POST", "/api/auth/verify-email"): "unauthenticated verification flow",
    ("GET", "/api/consent"): "caller's own consent",
    ("PUT", "/api/consent"): "caller's own consent",
    ("GET", "/api/connectors/callback"): "record comes from the signed OAuth state, "
                                         "re-checked against membership",
    ("POST", "/api/auto-export/push"): "push-token auth; the token is bound to one record",
    ("GET", "/api/healthkit/capabilities"): "static type registry",
    ("GET", "/api/healthkit/sync/cursors"): "caller's own device cursors",
    ("POST", "/api/healthkit/sync/deletions"): "caller's own device; deletion sync is a stub",
    ("GET", "/api/settings/registry"): "static settings registry",
    ("GET", "/api/settings/effective"): "caller's own settings",
    ("PATCH", "/api/settings/user"): "caller's own settings",
    ("GET", "/api/llm-providers"): "provider catalog",
    ("GET", "/api/llm-providers/credentials"): "caller's own keys",
    ("POST", "/api/llm-providers/credentials"): "caller's own keys",
    ("DELETE", "/api/llm-providers/credentials/{cred_id}"): "caller's own keys; probed",
    ("GET", "/api/llm-providers/usage"): "caller's own usage",
    ("GET", "/api/instance/info"): "public instance metadata",
    ("POST", "/api/invitations/preview"): "invite-token auth",
    ("GET", "/api/invitations/preview"): "invite-token auth",
    ("POST", "/api/invitations/accept"): "invite-token auth",
}

# Record-scoped routes with a path id that the live matrix does not
# substitute, and why.
NOT_PROBED: dict[tuple[str, str], str] = {
    ("POST", "/api/connectors/{slug}/connect"): "slug names a connector in the shared "
                                                "catalog, not record data",
    ("POST", "/api/discover/{item_id:path}/dismiss"): "writes an opaque key into the "
                                                      "caller's own record; reads nothing",
    ("POST", "/api/discover/{item_id:path}/undismiss"): "same as dismiss",
}


# (method, path, field) -> why no probe fills it with another record's id.
FIELDS_NOT_PROBED: dict[tuple[str, str, str], str] = {
    ("POST", "/api/healthkit/sync", "body:device_id"): "the client's own device "
                                                       "identifier, not a stored row id",
    ("POST", "/api/calendar/sources", "body:external_id"): "the device calendar's id, "
                                                           "chosen by the client",
    ("POST", "/api/calendar/google/credentials/{credential_id}/bind", "body:external_id"):
        "a Google calendar id; the credential in the path is probed",
}

ID_FIELD = re.compile(r"(_id|_ids|slug)$")


def _id_fields(dependant: Any) -> Iterator[str]:
    for q in dependant.query_params:
        if ID_FIELD.search(q.name):
            yield f"query:{q.name}"
    for b in dependant.body_params:
        fields = getattr(b.field_info.annotation, "model_fields", None)
        if fields:
            yield from (f"body:{n}" for n in fields if ID_FIELD.search(n))
        elif ID_FIELD.search(b.name):
            yield f"body:{b.name}"
    for sub in dependant.dependencies:
        yield from _id_fields(sub)


def _record_scoped_id_fields() -> set[tuple[str, str, str]]:
    from ownchart.main import app

    out: set[tuple[str, str, str]] = set()
    for path, route in _api_routes(list(app.routes)):
        assert isinstance(route, APIRoute)
        if get_auth_context not in list(_walk(route.dependant)):
            continue
        for field in _id_fields(route.dependant):
            out |= {(m, path, field) for m in route.methods or ()}
    return out


@pytest.fixture(scope="module")
def inventory() -> list[RouteInfo]:
    return route_inventory()


def test_inventory_sees_the_app(inventory: list[RouteInfo]) -> None:
    scoped = [r for r in inventory if r.record_scoped]
    assert len(scoped) >= 110, len(scoped)
    assert {r.min_role for r in scoped} >= {None, "viewer", "caregiver", "owner"}
    assert sum(r.admin_only for r in inventory) >= 10


def test_every_route_is_record_scoped_admin_or_explained(inventory: list[RouteInfo]) -> None:
    unexplained = sorted(
        f"{r.method} {r.path}"
        for r in inventory
        if not r.record_scoped and not r.admin_only
        and (r.method, r.path) not in NOT_RECORD_SCOPED
    )
    assert not unexplained, (
        "routes with no active record and no entry in NOT_RECORD_SCOPED; scope them "
        "with get_auth_context or explain why they hold no record data:\n"
        + "\n".join(unexplained)
    )


def test_explanations_are_not_stale(inventory: list[RouteInfo]) -> None:
    live = {(r.method, r.path) for r in inventory}
    scoped = {(r.method, r.path) for r in inventory if r.record_scoped}
    assert not set(NOT_RECORD_SCOPED) - live, set(NOT_RECORD_SCOPED) - live
    assert not set(NOT_RECORD_SCOPED) & scoped, set(NOT_RECORD_SCOPED) & scoped
    assert not set(NOT_PROBED) - scoped, set(NOT_PROBED) - scoped


def test_every_record_scoped_id_route_has_a_substitution_probe(
    inventory: list[RouteInfo],
) -> None:
    probed = {(p.method, p.template) for p in PROBES}
    missing = sorted(
        f"{r.method} {r.path}"
        for r in inventory
        if r.record_scoped and "{" in r.path
        and (r.method, r.path) not in probed
        and (r.method, r.path) not in NOT_PROBED
    )
    assert not missing, (
        "record-scoped routes taking an id with no probe in "
        "test_cross_record_authz_pg.PROBES:\n" + "\n".join(missing)
    )


def test_every_probe_targets_a_live_route(inventory: list[RouteInfo]) -> None:
    live = {(r.method, r.path) for r in inventory}
    stale = sorted(
        f"{p.method} {p.template}"
        for p in (*PROBES, *SCOPE_PROBES)
        if (p.method, p.template) not in live
    )
    assert not stale, stale


def test_every_id_field_in_a_body_or_query_has_a_probe() -> None:
    fields = _record_scoped_id_fields()
    # The walk sees fields at all (a collapse would make this vacuous).
    assert ("POST", "/api/facts/bulk", "body:fact_ids") in fields
    covered = {(p.method, p.template, f) for p in (*PROBES, *SCOPE_PROBES) for f in p.covers}
    missing = sorted(
        " ".join(f) for f in fields - covered - set(FIELDS_NOT_PROBED)
    )
    assert not missing, (
        "id-like body/query fields on record-scoped routes that no probe fills with "
        "another record's id:\n" + "\n".join(missing)
    )
    assert not set(FIELDS_NOT_PROBED) - fields, set(FIELDS_NOT_PROBED) - fields
    # Probes claim only fields that exist (scope is a free-form dict the
    # walk cannot see into, so it is pinned by name).
    claimed = covered - {("POST", "/api/conversations", "body:scope")}
    assert not claimed - fields, claimed - fields


def _before(src: str, check: str, call: str) -> bool:
    return 0 <= src.find(check) < src.find(call)


def test_source_sensemake_checks_the_record_before_the_model_call() -> None:
    src = inspect.getsource(sensemaking_routes.run_source_sensemake)
    assert _before(src, "src.person_record_id != ctx.active_record_id", "summarize_source(")


def test_episode_intelligence_checks_fact_and_event_records_first() -> None:
    src = inspect.getsource(episodes_routes.run_intelligence_route)
    assert _before(src, "fact.person_record_id != ctx.active_record_id",
                   "run_episode_intelligence(")
    assert _before(src, "ep.person_record_id != ctx.active_record_id",
                   "run_episode_intelligence(")
    assert _before(src, "ep.user_id != user.id", "run_episode_intelligence(")
