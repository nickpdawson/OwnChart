"""P1-8a: trusted-proxy client-IP resolution.

The old limiter took X-Forwarded-For's leftmost value unconditionally, so any
client could spoof `X-Forwarded-For: 1.2.3.4` and dodge a per-IP throttle.
These pin the new rule: forwarded headers are believed ONLY when the direct
socket peer is a configured trusted proxy; otherwise the peer wins and the
headers are ignored.
"""

from __future__ import annotations

import socket
from types import SimpleNamespace
from typing import Any

import pytest

from ownchart.core import rate_limit as rl
from ownchart.core.config import get_settings
from ownchart.core.rate_limit import extract_client_ip

NPM = "10.25.1.182"
NPM2 = "10.25.1.183"
CLIENT = "203.0.113.7"
WEB = "172.18.0.4"
ATTACKER = "198.51.100.66"
CF_RANGE = "173.245.48.0/20"
CF_EDGE = "173.245.48.10"


def test_no_peer_is_unknown():
    assert extract_client_ip(
        peer=None, xff="1.2.3.4", cf_connecting_ip=None, trusted_cidrs=[],
    ) == "unknown"


def test_untrusted_peer_ignores_spoofed_xff():
    # Direct client sends a spoofed XFF; with no trusted proxies we must use
    # the socket peer and ignore the header entirely.
    assert extract_client_ip(
        peer="198.51.100.9",
        xff="1.2.3.4",
        cf_connecting_ip="5.6.7.8",
        trusted_cidrs=[],
    ) == "198.51.100.9"


def test_untrusted_peer_with_configured_proxies_still_ignores_xff():
    # A trust list exists, but THIS peer isn't in it → still peer-only.
    assert extract_client_ip(
        peer="198.51.100.9",
        xff=CLIENT,
        cf_connecting_ip=None,
        trusted_cidrs=[f"{NPM}/32"],
    ) == "198.51.100.9"


def test_one_trusted_hop_extracts_client():
    assert extract_client_ip(
        peer=NPM,
        xff=CLIENT,
        cf_connecting_ip=None,
        trusted_cidrs=[f"{NPM}/32"],
    ) == CLIENT


def test_two_trusted_hops_walk_right_to_left():
    # chain: client -> NPM2 -> NPM (peer). XFF="client, NPM2". Walking
    # right-to-left skips the trusted NPM2 hop and returns the client.
    assert extract_client_ip(
        peer=NPM,
        xff=f"{CLIENT}, {NPM2}",
        cf_connecting_ip=None,
        trusted_cidrs=[f"{NPM}/32", f"{NPM2}/32"],
    ) == CLIENT


def test_cidr_block_matches_trusted_peer():
    assert extract_client_ip(
        peer="173.245.48.10",
        xff=CLIENT,
        cf_connecting_ip=None,
        trusted_cidrs=["173.245.48.0/20"],
    ) == CLIENT


def test_cf_connecting_ip_ignored_without_cloudflare_config() -> None:
    # ownchart#115: a trusted peer alone no longer makes CF-Connecting-IP
    # believable. Any client could send it and pick its own bucket.
    assert extract_client_ip(
        peer=NPM,
        xff=CLIENT,
        cf_connecting_ip="203.0.113.99",
        trusted_cidrs=[f"{NPM}/32"],
    ) == CLIENT


def test_cf_connecting_ip_honored_when_handing_hop_is_cloudflare() -> None:
    # chain: client -> Cloudflare edge -> NPM -> web (peer). NPM appended the
    # edge address; the edge is in the Cloudflare ranges, so its header holds.
    assert extract_client_ip(
        peer=NPM,
        xff=f"{CLIENT}, {CF_EDGE}",
        cf_connecting_ip="203.0.113.99",
        trusted_cidrs=[f"{NPM}/32"],
        cloudflare_cidrs=[CF_RANGE],
    ) == "203.0.113.99"


def test_cf_connecting_ip_spoof_from_non_cloudflare_hop_is_ignored() -> None:
    # Same config, but the request bypassed Cloudflare and hit the proxy
    # directly: the handing hop is the attacker, so their header is ignored.
    assert extract_client_ip(
        peer=NPM,
        xff=f"10.9.9.9, {ATTACKER}",
        cf_connecting_ip="10.9.9.9",
        trusted_cidrs=[f"{NPM}/32"],
        cloudflare_cidrs=[CF_RANGE],
    ) == ATTACKER


def test_invalid_cf_connecting_ip_falls_back_to_handing_hop() -> None:
    assert extract_client_ip(
        peer=NPM,
        xff=f"{CLIENT}, {CF_EDGE}",
        cf_connecting_ip="not-an-ip",
        trusted_cidrs=[f"{NPM}/32"],
        cloudflare_cidrs=[CF_RANGE],
    ) == CF_EDGE


def test_web_hop_with_npm_appended_client_ignores_spoofed_left_entries() -> None:
    # Compose: browser -> NPM -> web (peer, trusted). The client sent its own
    # XFF; NPM appended the real address on the right. Walking right-to-left
    # stops at the first untrusted hop, so the spoofed left entry is unused.
    assert extract_client_ip(
        peer=WEB,
        xff=f"1.2.3.4, {CLIENT}",
        cf_connecting_ip=None,
        trusted_cidrs=[f"{WEB}/32"],
    ) == CLIENT


def test_distinct_browsers_behind_web_hop_get_distinct_buckets() -> None:
    got = {
        extract_client_ip(
            peer=WEB, xff=ip, cf_connecting_ip=None, trusted_cidrs=[f"{WEB}/32"],
        )
        for ip in ("203.0.113.7", "203.0.113.8", "198.51.100.3")
    }
    assert len(got) == 3


def test_ipv4_mapped_addresses_fold_to_ipv4() -> None:
    # Node writes socket peers as ::ffff:a.b.c.d.
    assert extract_client_ip(
        peer=WEB,
        xff=f"::ffff:{CLIENT}",
        cf_connecting_ip=None,
        trusted_cidrs=[f"{WEB}/32"],
    ) == CLIENT
    assert extract_client_ip(
        peer=f"::ffff:{WEB}",
        xff=CLIENT,
        cf_connecting_ip=None,
        trusted_cidrs=[f"{WEB}/32"],
    ) == CLIENT


def test_cf_connecting_ip_ignored_when_peer_untrusted():
    # CF-Connecting-IP is only meaningful behind a trusted proxy; a direct
    # client sending it must not be believed.
    assert extract_client_ip(
        peer="198.51.100.9",
        xff=None,
        cf_connecting_ip="203.0.113.99",
        trusted_cidrs=[f"{NPM}/32"],
    ) == "198.51.100.9"


def test_all_hops_trusted_falls_back_to_peer():
    assert extract_client_ip(
        peer=NPM,
        xff=f"{NPM2}, {NPM}",
        cf_connecting_ip=None,
        trusted_cidrs=[f"{NPM}/32", f"{NPM2}/32"],
    ) == NPM


def test_invalid_xff_hop_skipped():
    assert extract_client_ip(
        peer=NPM,
        xff=f"garbage, {CLIENT}",
        cf_connecting_ip=None,
        trusted_cidrs=[f"{NPM}/32"],
    ) == CLIENT


def test_malformed_trusted_cidr_is_skipped_not_trusted():
    # A bad allowlist entry must not accidentally trust the peer.
    assert extract_client_ip(
        peer="198.51.100.9",
        xff=CLIENT,
        cf_connecting_ip=None,
        trusted_cidrs=["not-a-cidr"],
    ) == "198.51.100.9"


# ---------------------------------------------------------------------------
# The compose web hop, named by OWNCHART_TRUSTED_WEB_HOST


def _fake_request(peer: str, headers: dict[str, str]) -> Any:
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=peer))


def _cfg(trusted: list[str] | None = None, cloudflare: list[str] | None = None) -> Any:
    return SimpleNamespace(server=SimpleNamespace(
        trusted_proxies=trusted or [], cloudflare_proxy_cidrs=cloudflare or [],
    ))


def test_client_ip_trusts_resolved_web_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rl, "get_app_config", lambda: _cfg())
    monkeypatch.setattr(get_settings(), "trusted_web_host", "web")
    monkeypatch.setattr(rl, "_HOST_CACHE", {})
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda host, port, **kw: [(2, 1, 6, "", (WEB, 0))] if host == "web" else [],
    )
    req = _fake_request(WEB, {"x-forwarded-for": CLIENT})
    assert rl.client_ip(req) == CLIENT


def test_client_ip_without_web_host_keeps_old_behaviour(monkeypatch: pytest.MonkeyPatch) -> None:
    # Unset (non-compose) = the web hop is not trusted; the peer is the bucket.
    monkeypatch.setattr(rl, "get_app_config", lambda: _cfg())
    monkeypatch.setattr(get_settings(), "trusted_web_host", "")
    req = _fake_request(WEB, {"x-forwarded-for": CLIENT})
    assert rl.client_ip(req) == WEB


def test_client_ip_ignores_cf_header_unless_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rl, "get_app_config", lambda: _cfg(trusted=[f"{WEB}/32"]))
    monkeypatch.setattr(get_settings(), "trusted_web_host", "")
    req = _fake_request(WEB, {"x-forwarded-for": CLIENT, "cf-connecting-ip": "9.9.9.9"})
    assert rl.client_ip(req) == CLIENT


def test_client_ip_honors_cf_header_from_cloudflare_hop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        rl, "get_app_config", lambda: _cfg(trusted=[f"{WEB}/32"], cloudflare=[CF_RANGE]),
    )
    monkeypatch.setattr(get_settings(), "trusted_web_host", "")
    req = _fake_request(
        WEB, {"x-forwarded-for": f"{CLIENT}, {CF_EDGE}", "cf-connecting-ip": CLIENT},
    )
    assert rl.client_ip(req) == CLIENT


def test_unresolvable_web_host_trusts_nothing_and_is_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def _fail(host: str, port: Any, **kw: Any) -> Any:
        calls.append(host)
        raise OSError("no such host")

    monkeypatch.setattr(rl, "_HOST_CACHE", {})
    monkeypatch.setattr(socket, "getaddrinfo", _fail)
    assert rl._resolve_trusted_host("web", now=1000.0) == []
    assert rl._resolve_trusted_host("web", now=1010.0) == []
    assert calls == ["web"]
    # Re-resolves once the cache entry expires (a recreated container).
    rl._resolve_trusted_host("web", now=1000.0 + rl._HOST_CACHE_TTL_SECONDS + 1)
    assert calls == ["web", "web"]


def test_resolved_host_entries_are_single_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rl, "_HOST_CACHE", {})
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda host, port, **kw: [
            (2, 1, 6, "", (WEB, 0)),
            (2, 1, 6, "", (WEB, 0)),
            (10, 1, 6, "", ("fd00::4", 0, 0, 0)),
        ],
    )
    assert rl._resolve_trusted_host("web", now=0.0) == [f"{WEB}/32", "fd00::4/128"]


def test_rate_limit_ip_buckets_ipv6_by_64() -> None:
    assert rl.rate_limit_ip("2001:db8:1:2:aaaa::1") == "2001:db8:1:2::/64"
    assert rl.rate_limit_ip("2001:db8:1:2:bbbb::9") == "2001:db8:1:2::/64"
    assert rl.rate_limit_ip(CLIENT) == CLIENT
    assert rl.rate_limit_ip("unknown") == "unknown"
