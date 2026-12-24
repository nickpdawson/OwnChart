"""Connector SSRF, client-secret exfiltration and OAuth write-access
guards (ownchart#111, #119, #122).

What this pins:
  - core.net_guard refuses every non-public answer a host resolves to,
    over IPv4 and IPv6, including IPv4-mapped / NAT64 / 6to4 forms.
  - POST /api/connectors is instance-admin only and requires an https
    fhir_base on a public host and a known ehr_vendor.
  - /connect refuses a private or non-https fhir_base and cached
    authorize/token endpoints that are not https on a public host.
  - SMART discovery refuses endpoints that point at internal hosts.
  - The vendor client secret only goes to a token endpoint on the
    FHIR base host or the vendor's own domain.
  - FHIR pagination never sends the bearer token to a `next` link off
    the FHIR base origin, over http, or to a private address.
  - The EHR and Google OAuth callbacks re-check caregiver+ access on
    the signed record; Google state nonces are single use.

DNS is stubbed everywhere: `socket.getaddrinfo` is replaced by a fixed
host → addresses map.
"""

from __future__ import annotations

import socket
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient

from ownchart.core import net_guard, oauth_nonce, record_access
from ownchart.core.net_guard import (
    UnsafeDestinationError,
    resolve_public_addresses,
    same_origin,
    validate_public_https_url,
)
from ownchart.core.oauth_state import sign_oauth_state
from ownchart.ingest import fhir, fhir_attachments
from ownchart.ingest.google_calendar import GoogleAuthError
from ownchart.models.oauth_session import OAuthSession
from ownchart.models.provider_connection import ProviderConnection
from ownchart.models.provider_connector import ProviderConnector
from ownchart.routes import calendar_google, connectors
from ownchart.tests.conftest import authed_client

DNS = dict[str, str | list[str]]

PUBLIC_V4 = "93.184.216.34"
PUBLIC_V6 = "2606:2800:220:1:248:1893:25c8:1946"


@pytest.fixture
def dns(monkeypatch: pytest.MonkeyPatch) -> dict[str, str | list[str]]:
    """Map host → address or list of addresses; unknown hosts fail."""
    mapping: dict[str, str | list[str]] = {}

    def _stub(host: str, port: int | None, *args: Any, **kwargs: Any) -> list[Any]:
        if host not in mapping:
            raise socket.gaierror(f"unknown host {host}")
        ips = mapping[host]
        out: list[Any] = []
        for ip in [ips] if isinstance(ips, str) else ips:
            fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
            out.append((fam, socket.SOCK_STREAM, 6, "", (ip, port or 0)))
        return out

    monkeypatch.setattr(socket, "getaddrinfo", _stub)
    return mapping


# ---------------------------------------------------------------------------
# net_guard


@pytest.mark.parametrize(
    "ip,reason",
    [
        ("127.0.0.1", "loopback"),
        ("10.15.15.99", "private_range"),
        ("172.16.0.1", "private_range"),
        ("192.168.1.1", "private_range"),
        ("169.254.169.254", "metadata_service"),
        ("169.254.1.1", "link_local"),
        ("100.64.0.1", "not_global"),
        ("0.0.0.0", "unspecified"),
        ("224.0.0.1", "multicast"),
        ("::1", "loopback"),
        ("fe80::1", "link_local"),
        ("fd12:3456::1", "private_range"),
        ("fd00:ec2::254", "metadata_service"),
        ("::ffff:127.0.0.1", "loopback"),
        ("::ffff:10.0.0.1", "private_range"),
        ("::ffff:169.254.169.254", "metadata_service"),
        ("64:ff9b::a00:1", "private_range"),  # NAT64 of 10.0.0.1
        ("2002:a00:1::1", "private_range"),  # 6to4 of 10.0.0.1
        ("2001:0:4136:e378:8000:63bf:3fff:fdd2", "tunneled_address"),  # Teredo
        ("fec0::1", "site_local"),
    ],
)
def test_classify_rejects_non_public(ip: str, reason: str) -> None:
    import ipaddress

    assert net_guard.classify_ip(ipaddress.ip_address(ip)) == reason


@pytest.mark.parametrize("ip", [PUBLIC_V4, PUBLIC_V6, "::ffff:93.184.216.34"])
def test_classify_accepts_public(ip: str) -> None:
    import ipaddress

    assert net_guard.classify_ip(ipaddress.ip_address(ip)) is None


def test_resolve_rejects_private_aaaa_next_to_public_a(dns: DNS) -> None:
    dns["dual.example"] = [PUBLIC_V4, "::1"]
    with pytest.raises(UnsafeDestinationError) as ei:
        resolve_public_addresses("dual.example", 443)
    assert ei.value.reason == "loopback"


def test_resolve_rejects_mapped_private(dns: DNS) -> None:
    dns["mapped.example"] = [PUBLIC_V4, "::ffff:192.168.0.10"]
    with pytest.raises(UnsafeDestinationError):
        resolve_public_addresses("mapped.example", 443)


def test_resolve_returns_all_public_addresses(dns: DNS) -> None:
    dns["ok.example"] = [PUBLIC_V4, PUBLIC_V6]
    assert resolve_public_addresses("ok.example", 443) == [PUBLIC_V4, PUBLIC_V6]


def test_resolve_unresolvable(dns: DNS) -> None:
    with pytest.raises(UnsafeDestinationError) as ei:
        resolve_public_addresses("nowhere.invalid", 443)
    assert ei.value.reason == "unresolvable"


def test_resolve_ip_literal_without_dns(dns: DNS) -> None:
    with pytest.raises(UnsafeDestinationError):
        resolve_public_addresses("10.0.0.1")
    with pytest.raises(UnsafeDestinationError):
        resolve_public_addresses("::1")
    assert resolve_public_addresses(PUBLIC_V4) == [PUBLIC_V4]


@pytest.mark.parametrize(
    "url,reason",
    [
        ("http://ok.example/fhir", "not_https"),
        ("javascript:alert(1)", "not_https"),
        ("data:text/html,x", "not_https"),
        ("https://user:pw@ok.example/fhir", "userinfo_not_allowed"),
        ("https:///nohost", "host_missing"),
        ("", "url_empty"),
    ],
)
def test_validate_url_shape(dns: DNS, url: str, reason: str) -> None:
    dns["ok.example"] = PUBLIC_V4
    with pytest.raises(UnsafeDestinationError) as ei:
        validate_public_https_url(url)
    assert ei.value.reason == reason


def test_validate_url_ipv6_literal_private_rejected(dns: DNS) -> None:
    with pytest.raises(UnsafeDestinationError):
        validate_public_https_url("https://[::1]/fhir")
    with pytest.raises(UnsafeDestinationError):
        validate_public_https_url("https://[::ffff:10.0.0.1]/fhir")


def test_same_origin() -> None:
    assert same_origin("https://a.example/x", "https://A.example:443/y")
    assert not same_origin("https://a.example/x", "http://a.example/x")
    assert not same_origin("https://a.example/x", "https://a.example:8443/x")
    assert not same_origin("https://a.example.evil/x", "https://a.example/x")


def test_attachment_host_check_sees_ipv6(dns: DNS) -> None:
    dns["files.example"] = [PUBLIC_V4, "fd00::5"]
    with pytest.raises(fhir_attachments.AttachmentUrlError, match="private_range"):
        fhir_attachments.resolve_attachment_url(
            "https://fhir.example/R4", "https://files.example/Binary/1",
        )


# ---------------------------------------------------------------------------
# POST /api/connectors (#111)


class _Result:
    def __init__(self, obj: Any = None) -> None:
        self._obj = obj

    def scalar_one_or_none(self) -> Any:
        return self._obj


class _CatalogDB:
    """Fake session for create_connector / start_connect."""

    def __init__(self, connector: Any = None) -> None:
        self.connector = connector
        self.added: list[object] = []
        self.commits = 0

    async def execute(self, _stmt: Any) -> _Result:
        return _Result(self.connector)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()


def _with_db(app: Any, db: Any) -> None:
    from ownchart.core.db import get_session

    async def _session() -> AsyncIterator[Any]:
        yield db

    app.dependency_overrides[get_session] = _session


def _create(client: TestClient, **body: str) -> httpx.Response:
    payload = {"name": "Test Health", "fhir_base": "https://fhir.test.example/R4",
               "ehr_vendor": "epic"}
    payload.update(body)
    resp: httpx.Response = client.post("/api/connectors", json=payload)
    return resp


def test_create_connector_admin_happy_path(app_fixture: Any, dns: DNS) -> None:
    dns["fhir.test.example"] = PUBLIC_V4
    db = _CatalogDB()
    _with_db(app_fixture, db)
    c = authed_client(app_fixture, role="owner", is_instance_admin=True)
    r = _create(c)
    assert r.status_code == 201, r.text
    assert db.commits == 1
    assert cast(ProviderConnector, db.added[0]).ehr_vendor == "epic"


@pytest.mark.parametrize(
    "fhir_base",
    [
        "http://fhir.test.example/R4",
        "https://internal.test.example/R4",
        "https://10.15.15.99/R4",
        "https://[::1]/R4",
        "https://169.254.169.254/latest",
        "javascript:alert(1)",
    ],
)
def test_create_connector_rejects_unsafe_fhir_base(
    app_fixture: Any, dns: DNS, fhir_base: str,
) -> None:
    dns["fhir.test.example"] = PUBLIC_V4
    dns["internal.test.example"] = [PUBLIC_V4, "fd00::10"]
    db = _CatalogDB()
    _with_db(app_fixture, db)
    c = authed_client(app_fixture, role="owner", is_instance_admin=True)
    r = _create(c, fhir_base=fhir_base)
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "unsafe_connector_url"
    assert db.added == []


def test_create_connector_rejects_unknown_vendor(app_fixture: Any, dns: DNS) -> None:
    """The vendor names the OWNCHART_<VENDOR>_CLIENT_SECRET env var;
    an arbitrary value could read another integration's secret."""
    dns["fhir.test.example"] = PUBLIC_V4
    _with_db(app_fixture, _CatalogDB())
    c = authed_client(app_fixture, role="owner", is_instance_admin=True)
    r = _create(c, ehr_vendor="google_calendar")
    assert r.status_code == 400


def test_client_secret_for_unknown_vendor_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OWNCHART_GOOGLE_CALENDAR_CLIENT_SECRET", "gsecret")
    assert connectors._client_secret_for("google_calendar") is None


# ---------------------------------------------------------------------------
# POST /api/connectors/{slug}/connect (#111)


def _connector(**kw: Any) -> ProviderConnector:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        slug="test-health",
        name="Test Health",
        ehr_vendor="epic",
        fhir_base="https://fhir.test.example/R4",
        client_id="cid",
        scopes="openid",
        enabled=True,
        authorize_endpoint="https://fhir.test.example/oauth2/authorize",
        token_endpoint="https://fhir.test.example/oauth2/token",
    )
    base.update(kw)
    return ProviderConnector(**base)


def test_connect_happy_path_returns_https_authorize_url(app_fixture: Any, dns: DNS) -> None:
    dns["fhir.test.example"] = PUBLIC_V4
    _with_db(app_fixture, _CatalogDB(_connector()))
    c = authed_client(app_fixture, role="caregiver")
    r = c.post("/api/connectors/test-health/connect")
    assert r.status_code == 200, r.text
    assert r.json()["authorize_url"].startswith("https://fhir.test.example/oauth2/authorize?")


@pytest.mark.parametrize(
    "overrides",
    [
        {"fhir_base": "https://10.0.0.5/R4"},
        {"fhir_base": "http://fhir.test.example/R4"},
        {"authorize_endpoint": "javascript:alert(document.cookie)//"},
        {"authorize_endpoint": "data:text/html,<script>alert(1)</script>"},
        {"token_endpoint": "https://127.0.0.1:9000/token"},
        {"token_endpoint": "https://internal.test.example/token"},
    ],
)
def test_connect_rejects_unsafe_connector_urls(
    app_fixture: Any, dns: DNS, overrides: dict[str, str],
) -> None:
    dns["fhir.test.example"] = PUBLIC_V4
    dns["internal.test.example"] = "10.15.15.5"
    db = _CatalogDB(_connector(**overrides))
    _with_db(app_fixture, db)
    c = authed_client(app_fixture, role="caregiver")
    r = c.post("/api/connectors/test-health/connect")
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "unsafe_connector_url"
    assert db.added == []  # no OAuthSession created


def _install_transport(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    real = httpx.AsyncClient

    def factory(**kw: Any) -> httpx.AsyncClient:
        kw.pop("transport", None)
        return real(transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


@pytest.mark.parametrize(
    "smart",
    [
        {"authorization_endpoint": "https://fhir.test.example/auth",
         "token_endpoint": "https://metadata.test.example/token"},
        {"authorization_endpoint": "javascript:alert(1)",
         "token_endpoint": "https://fhir.test.example/token"},
        {"authorization_endpoint": "https://fhir.test.example/auth",
         "token_endpoint": "http://fhir.test.example/token"},
    ],
)
async def test_discovery_rejects_unsafe_endpoints(
    monkeypatch: pytest.MonkeyPatch, dns: DNS, smart: dict[str, str],
) -> None:
    dns["fhir.test.example"] = PUBLIC_V4
    dns["metadata.test.example"] = "169.254.169.254"
    _install_transport(monkeypatch, lambda req: httpx.Response(200, json=smart))
    with pytest.raises(UnsafeDestinationError):
        await fhir.discover_smart_config("https://fhir.test.example/R4")


async def test_discovery_refuses_private_fhir_base_before_fetching(
    monkeypatch: pytest.MonkeyPatch, dns: DNS,
) -> None:
    dns["fhir.internal.example"] = "10.0.0.9"
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(200, json={})

    _install_transport(monkeypatch, handler)
    with pytest.raises(UnsafeDestinationError):
        await fhir.discover_smart_config("https://fhir.internal.example/R4")
    assert seen == []


# ---------------------------------------------------------------------------
# client_secret host guard (#111)


@pytest.mark.parametrize(
    "token_endpoint,fhir_base,vendor,allowed",
    [
        # Epic: token endpoint on the health system's own FHIR host.
        ("https://fhir.health.example/oauth2/token",
         "https://fhir.health.example/api/FHIR/R4", "epic", True),
        ("https://fhir.epic.com/interconnect-fhir-oauth/oauth2/token",
         "https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4", "epic", True),
        # Cerner: FHIR and token hosts differ, both under cerner.com.
        ("https://authorization.cerner.com/tenants/t/protocols/oauth2/profiles/smart-v1/token",
         "https://fhir-myrecord.cerner.com/r4/t", "cerner", True),
        # Athena / ModMed: same host.
        ("https://api.platform.athenahealth.com/oauth2/v1/token",
         "https://api.platform.athenahealth.com/fhir/r4", "athena", True),
        ("https://mmapi.ema-api.com/ema-prod/firm/f/ema/ws/oauth2/grant",
         "https://mmapi.ema-api.com/ema-prod/firm/f/ema/fhir/v2", "modmed", True),
        # Exfiltration attempts.
        ("https://collector.attacker.example/token",
         "https://fhir.health.example/api/FHIR/R4", "epic", False),
        ("https://epic.com.attacker.example/token",
         "https://fhir.health.example/api/FHIR/R4", "epic", False),
        ("https://attacker.example/token",
         "https://fhir-myrecord.cerner.com/r4/t", "cerner", False),
        ("https://authorization.cerner.com/token", "https://fhir.health.example/R4", "epic", False),
        ("http://fhir.health.example/oauth2/token",
         "http://fhir.health.example/api/FHIR/R4", "epic", False),
        ("https://other.example/token", None, "unknown", False),
    ],
)
def test_client_secret_allowed(
    token_endpoint: str, fhir_base: str | None, vendor: str, allowed: bool,
) -> None:
    assert fhir.client_secret_allowed(
        token_endpoint=token_endpoint, fhir_base=fhir_base, ehr_vendor=vendor,
    ) is allowed


async def _no_dns(url: str) -> None:
    return None


async def test_exchange_withholds_secret_from_foreign_token_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.host, req.headers.get("authorization")))
        return httpx.Response(200, json={"access_token": "a"})

    _install_transport(monkeypatch, handler)
    monkeypatch.setattr(fhir, "assert_public_https", _no_dns)
    common = dict(client_id="cid", code="c", redirect_uri="https://own.example/cb",
                  pkce_verifier="v", client_secret="TOPSECRET", ehr_vendor="epic")
    await fhir.exchange_code_for_token(
        token_endpoint="https://collector.attacker.example/token",
        fhir_base="https://fhir.health.example/R4", **common,
    )
    await fhir.exchange_code_for_token(
        token_endpoint="https://fhir.health.example/oauth2/token",
        fhir_base="https://fhir.health.example/R4", **common,
    )
    assert seen[0] == ("collector.attacker.example", None)
    assert seen[1][0] == "fhir.health.example"
    assert seen[1][1] is not None and seen[1][1].startswith("Basic ")


async def test_refresh_withholds_secret_without_verified_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers.get("authorization"))
        return httpx.Response(200, json={"access_token": "a"})

    _install_transport(monkeypatch, handler)
    monkeypatch.setattr(fhir, "assert_public_https", _no_dns)
    await fhir.refresh_access_token(
        token_endpoint="https://elsewhere.example/token", client_id="cid",
        refresh_token="r", client_secret="TOPSECRET",
        fhir_base="https://fhir.health.example/R4", ehr_vendor="epic",
    )
    assert seen == [None]


async def test_exchange_refuses_private_token_endpoint(
    monkeypatch: pytest.MonkeyPatch, dns: DNS,
) -> None:
    dns["token.internal.example"] = "10.1.1.1"
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(200)

    _install_transport(monkeypatch, handler)
    with pytest.raises(UnsafeDestinationError):
        await fhir.exchange_code_for_token(
            token_endpoint="https://token.internal.example/token", client_id="cid",
            code="c", redirect_uri="https://own.example/cb", pkce_verifier="v",
            client_secret="TOPSECRET", fhir_base="https://token.internal.example/R4",
            ehr_vendor="epic",
        )
    assert sent == []


# ---------------------------------------------------------------------------
# FHIR pagination `next` links (#122)


def _page(entries: list[dict[str, str]], next_url: str | None = None) -> httpx.Response:
    link = [{"relation": "next", "url": next_url}] if next_url else []
    return httpx.Response(200, json={
        "resourceType": "Bundle",
        "entry": [{"resource": r} for r in entries],
        "link": link,
    })


async def _paginate(
    monkeypatch: pytest.MonkeyPatch, next_url: str,
) -> tuple[list[dict[str, Any]], list[tuple[str, str | None]], fhir.FhirSnapshot]:
    calls: list[tuple[str, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((str(req.url), req.headers.get("authorization")))
        if req.url.params.get("page") == "2":
            return _page([{"resourceType": "Condition", "id": "c2"}])
        return _page([{"resourceType": "Condition", "id": "c1"}], next_url)

    _install_transport(monkeypatch, handler)
    snap = fhir.FhirSnapshot()
    async with httpx.AsyncClient(headers={"Authorization": "Bearer PATIENT-TOKEN"}) as client:
        out = await fhir._fetch_paginated(
            client, "https://fhir.test.example/R4/Condition?patient=p1",
            snap=snap, fhir_base="https://fhir.test.example/R4",
        )
    return out, calls, snap


@pytest.mark.parametrize(
    "next_url",
    [
        "https://attacker.example/R4/Condition?page=2",
        "http://fhir.test.example/R4/Condition?page=2",
        "https://fhir.test.example:8443/R4/Condition?page=2",
        "//attacker.example/R4/Condition?page=2",
        "javascript:alert(1)",
    ],
)
async def test_next_link_off_origin_is_not_followed(
    monkeypatch: pytest.MonkeyPatch, dns: DNS, next_url: str,
) -> None:
    dns["fhir.test.example"] = PUBLIC_V4
    dns["attacker.example"] = PUBLIC_V4
    out, calls, snap = await _paginate(monkeypatch, next_url)
    assert [r["id"] for r in out] == ["c1"]
    assert len(calls) == 1  # the bearer token never left for the next link
    assert any("next link rejected" in f for f in snap.fetch_failures)


async def test_next_link_same_origin_private_resolution_rejected(
    monkeypatch: pytest.MonkeyPatch, dns: DNS,
) -> None:
    # The FHIR host now resolves to an internal address (rebinding).
    dns["fhir.test.example"] = [PUBLIC_V4, "::ffff:10.0.0.7"]
    out, calls, _snap = await _paginate(
        monkeypatch, "https://fhir.test.example/R4/Condition?page=2",
    )
    assert len(calls) == 1
    assert [r["id"] for r in out] == ["c1"]


@pytest.mark.parametrize(
    "next_url",
    ["https://fhir.test.example/R4/Condition?page=2", "Condition?page=2"],
)
async def test_next_link_same_origin_is_followed(
    monkeypatch: pytest.MonkeyPatch, dns: DNS, next_url: str,
) -> None:
    dns["fhir.test.example"] = PUBLIC_V4
    out, calls, _snap = await _paginate(monkeypatch, next_url)
    assert [r["id"] for r in out] == ["c1", "c2"]
    assert calls[1][0].startswith("https://fhir.test.example/R4/Condition?")
    assert calls[1][1] == "Bearer PATIENT-TOKEN"


# ---------------------------------------------------------------------------
# Write-access re-check (#119)


async def test_active_write_membership_query_excludes_viewers_and_revoked() -> None:
    captured = []

    class _DB:
        async def execute(self, stmt: Any) -> _Result:
            captured.append(stmt)
            return _Result(None)

        async def get(self, *_a: Any) -> Any:
            raise AssertionError("record lookup should not run without a membership")

    out = await record_access.active_write_membership(
        cast(Any, _DB()), user_id=uuid.uuid4(), person_record_id=uuid.uuid4(),
    )
    assert out is None
    sql = str(captured[0].compile(compile_kwargs={"literal_binds": True}))
    assert "revoked_at IS NULL" in sql
    assert "'caregiver'" in sql and "'owner'" in sql
    assert "'viewer'" not in sql


async def test_active_write_membership_refuses_disconnected_record() -> None:
    class _DB:
        async def execute(self, _stmt: Any) -> _Result:
            return _Result(SimpleNamespace(role="owner"))

        async def get(self, *_a: Any) -> Any:
            return SimpleNamespace(disconnected_at=datetime.now(UTC))

    assert await record_access.active_write_membership(
        cast(Any, _DB()), user_id=uuid.uuid4(), person_record_id=uuid.uuid4(),
    ) is None


class _CallbackDB:
    def __init__(self, sess: Any, connector: Any) -> None:
        self.sess = sess
        self.connector = connector
        self.deleted: list[object] = []

    async def get(self, model: Any, _pk: Any) -> Any:
        if model is OAuthSession:
            return self.sess
        if model is ProviderConnector:
            return self.connector
        return None

    async def execute(self, _stmt: Any) -> _Result:
        return _Result(None)

    async def delete(self, obj: Any) -> None:
        self.deleted.append(obj)

    async def commit(self) -> None:
        pass

    def add(self, _obj: Any) -> None:
        pass


def test_connector_callback_refuses_without_write_access(
    app_fixture: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A viewer (or revoked caregiver, or a disconnected record) must
    not bind an EHR connection; the code is never redeemed."""
    uid, rid = uuid.uuid4(), uuid.uuid4()
    sess = OAuthSession(
        id=uuid.uuid4(), user_id=uid, person_record_id=rid,
        connector_id=uuid.uuid4(), pkce_verifier="v",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    _with_db(app_fixture, _CallbackDB(sess, _connector()))

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    exchanged: list[object] = []

    async def _exchange(**kw: Any) -> Any:
        exchanged.append(kw)
        raise AssertionError("token exchange must not run")

    monkeypatch.setattr(connectors, "active_write_membership", _none)
    monkeypatch.setattr(fhir, "exchange_code_for_token", _exchange)
    state = sign_oauth_state(user_id=uid, person_record_id=rid, oauth_session_id=sess.id)
    c = authed_client(app_fixture, user_id=uid, active_record_id=rid, role="caregiver")
    r = c.get(f"/api/connectors/callback?code=abc&state={state}", follow_redirects=False)
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "record_access_revoked"
    assert exchanged == []


@pytest.fixture
def google(app_fixture: Any, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Google callback wiring: configured, fake DB, exchange recorder."""
    monkeypatch.setattr(calendar_google, "is_google_calendar_configured", lambda: True)
    _with_db(app_fixture, _CatalogDB())
    calls: list[str] = []

    async def _exchange(*, code: str) -> Any:
        calls.append(code)
        raise GoogleAuthError("stop here")

    monkeypatch.setattr(calendar_google, "exchange_code_for_token", _exchange)
    uid, signed_rid, active_rid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    client = authed_client(
        app_fixture, user_id=uid, active_record_id=active_rid, role="caregiver",
    )
    state = sign_oauth_state(user_id=uid, person_record_id=signed_rid)
    return SimpleNamespace(client=client, state=state, calls=calls, signed_rid=signed_rid)


def _membership_on(
    monkeypatch: pytest.MonkeyPatch, ok: bool, seen: list[uuid.UUID] | None = None,
) -> None:
    async def _check(_db: Any, *, user_id: uuid.UUID, person_record_id: uuid.UUID) -> Any:
        if seen is not None:
            seen.append(person_record_id)
        return SimpleNamespace(role="caregiver") if ok else None

    monkeypatch.setattr(calendar_google, "active_write_membership", _check)


def test_google_callback_refuses_without_write_access_on_signed_record(
    google: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[uuid.UUID] = []
    _membership_on(monkeypatch, False, seen)

    async def _claim(*_a: Any) -> bool:
        raise AssertionError("nonce must not be claimed")

    monkeypatch.setattr(calendar_google, "claim_oauth_nonce", _claim)
    r = google.client.get(f"/api/calendar/google/callback?code=c&state={google.state}")
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == "record_access_revoked"
    assert seen == [google.signed_rid]  # checked on the SIGNED record
    assert google.calls == []


def test_google_callback_replayed_state_refused(
    google: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _membership_on(monkeypatch, True)
    used: set[str] = set()

    async def _claim(flow: str, nonce: str) -> bool:
        if nonce in used:
            return False
        used.add(nonce)
        return True

    monkeypatch.setattr(calendar_google, "claim_oauth_nonce", _claim)
    url = f"/api/calendar/google/callback?code=c&state={google.state}"
    first = google.client.get(url)
    assert first.status_code == 400
    assert "google_token_exchange_failed" in first.text  # reached the exchange
    second = google.client.get(url)
    assert second.status_code == 400
    assert second.json()["detail"] == "oauth_state_already_used"
    assert google.calls == ["c"]  # the code was redeemed once


def test_google_callback_fails_closed_when_nonce_store_down(
    google: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _membership_on(monkeypatch, True)

    async def _down(*_a: Any) -> bool:
        raise oauth_nonce.NonceStoreUnavailable("down")

    monkeypatch.setattr(calendar_google, "claim_oauth_nonce", _down)
    r = google.client.get(f"/api/calendar/google/callback?code=c&state={google.state}")
    assert r.status_code == 503
    assert google.calls == []


async def test_claim_oauth_nonce_single_use(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Redis:
        def __init__(self) -> None:
            self.store: dict[str, str] = {}
            self.ttls: list[int] = []

        async def set(self, key: str, value: str, *, nx: bool, ex: int) -> bool | None:
            assert nx is True
            self.ttls.append(ex)
            if key in self.store:
                return None
            self.store[key] = value
            return True

    fake = _Redis()
    monkeypatch.setattr(oauth_nonce, "_client", fake)
    assert await oauth_nonce.claim_oauth_nonce("google_calendar", "n1") is True
    assert await oauth_nonce.claim_oauth_nonce("google_calendar", "n1") is False
    assert await oauth_nonce.claim_oauth_nonce("google_calendar", "n2") is True
    assert await oauth_nonce.claim_oauth_nonce("google_calendar", "") is False
    # The raw nonce is never a Redis key.
    assert not any("n1" in k.split(":")[-1] for k in fake.store)
    assert fake.ttls[0] > 600


async def test_claim_oauth_nonce_raises_when_redis_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Broken:
        async def set(self, *a: Any, **k: Any) -> bool:
            raise ConnectionError("redis down")

    monkeypatch.setattr(oauth_nonce, "_client", _Broken())
    with pytest.raises(oauth_nonce.NonceStoreUnavailable):
        await oauth_nonce.claim_oauth_nonce("google_calendar", "n1")


# ---------------------------------------------------------------------------
# /sync re-checks fhir_base before any token leaves (#111 / #122 review)


def test_sync_refuses_private_fhir_base_before_refresh_or_fetch(
    app_fixture: Any, monkeypatch: pytest.MonkeyPatch, dns: DNS,
) -> None:
    """A row created before the admin/public-host rule may point at an
    internal host. Sync must not send the bearer token there, nor
    refresh first."""
    dns["fhir.internal.example"] = "10.15.15.99"
    uid, rid = uuid.uuid4(), uuid.uuid4()
    connector = _connector(fhir_base="https://fhir.internal.example/R4")
    conn = ProviderConnection(
        id=uuid.uuid4(), user_id=uid, person_record_id=rid,
        connector_id=connector.id, access_token_enc=b"enc",
        refresh_token_enc=b"enc",
        expires_at=datetime.now(UTC) - timedelta(hours=1),
        patient_fhir_id="p1", status="connected",
    )

    class _SyncDB:
        commits = 0
        added: list[Any] = []

        async def get(self, model: Any, pk: Any) -> Any:
            if model is ProviderConnection:
                return conn
            if model is ProviderConnector:
                return connector
            return None

        async def commit(self) -> None:
            self.commits += 1

        def add(self, obj: Any) -> None:
            self.added.append(obj)

    db = _SyncDB()
    _with_db(app_fixture, db)

    async def _never(**kw: Any) -> Any:
        raise AssertionError("no refresh or fetch may run")

    monkeypatch.setattr(connectors, "decrypt_str", lambda v: "tok" if v else None)
    monkeypatch.setattr(fhir, "refresh_access_token", _never)
    monkeypatch.setattr(fhir, "fetch_patient_record", _never)
    c = authed_client(app_fixture, user_id=uid, active_record_id=rid, role="owner")
    r = c.post(f"/api/connectors/{conn.id}/sync")
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "unsafe_connector_url"
    assert conn.status == "error"
    assert db.commits == 1


async def test_fetch_patient_record_refuses_private_base(
    monkeypatch: pytest.MonkeyPatch, dns: DNS,
) -> None:
    dns["fhir.internal.example"] = "fd00::1"
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(200, json={})

    _install_transport(monkeypatch, handler)
    with pytest.raises(UnsafeDestinationError):
        await fhir.fetch_patient_record(
            fhir_base="https://fhir.internal.example/R4",
            access_token="PATIENT-TOKEN", patient_fhir_id="p1",
        )
    assert sent == []
