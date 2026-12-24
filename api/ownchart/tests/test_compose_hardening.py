"""Container limits, network split and pinned base images (ownchart#47, P1-5).

Pins what infra/docker-compose.yml and infra/docker-compose.demo.yml promise:

- every service has a memory and PID limit and no-new-privileges; the app
  containers (api, worker, migrate, web) also drop every capability;
- postgres and redis live only on an internal `data` network and publish no
  host port, so they have no route out and web cannot reach them;
- api and worker sit on both `edge` (route out to Anthropic, EHR FHIR
  servers, Google, SMTP) and `data`; migrate on `data` only; web on `edge`
  only;
- every upstream image (compose `image:` and Dockerfile `FROM`) carries an
  exact x.y.z tag plus a sha256 index digest.

The registry check that each digest is a multi-arch index with linux/amd64
and linux/arm64 needs the network, so it runs only with
OWNCHART_VERIFY_IMAGE_DIGESTS=1.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
INFRA = REPO_ROOT / "infra"
API_DOCKERFILE = REPO_ROOT / "api" / "Dockerfile"
WEB_DOCKERFILE = REPO_ROOT / "web" / "Dockerfile"

# ownchart/tests is copied into the api image, where infra/ and web/ are absent.
_IN_REPO = (INFRA / "docker-compose.yml").is_file() and WEB_DOCKERFILE.is_file()
pytestmark = pytest.mark.skipif(
    not _IN_REPO,
    reason="compose files and Dockerfiles are only present in a repo checkout",
)

STACKS = ["docker-compose.yml", "docker-compose.demo.yml"]
LONG_RUNNING = ("postgres", "redis", "api", "worker", "web")
APP_SERVICES = ("api", "worker", "migrate", "web")
# Images built from this repo; everything else is upstream and must be pinned.
LOCAL_IMAGES = {"ownchart-api", "ownchart-demo-api"}

# Floors, not targets: low enough to allow tuning, high enough that nobody
# sets a limit that OOM-kills a large PDF/OCR job or the Next server.
MIN_MEMORY = {
    "postgres": 1 << 30,
    "redis": 256 << 20,
    "api": 2 << 30,
    "worker": 2 << 30,
    "migrate": 512 << 20,
    "web": 512 << 20,
}
EXPECTED_NETWORKS = {
    "postgres": {"data"},
    "redis": {"data"},
    "migrate": {"data"},
    "api": {"edge", "data"},
    "worker": {"edge", "data"},
    "web": {"edge"},
}

_SIZE = re.compile(r"^(\d+)([bkmg]?)$")
_UNITS = {"": 1, "b": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30}
_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
_EXACT_VERSION = re.compile(r"(?<![\d.])\d+\.\d+\.\d+(?![\d.])")


def _load(name: str) -> dict[str, Any]:
    with (INFRA / name).open() as f:
        data: dict[str, Any] = yaml.safe_load(f)
    return data


def _services(name: str) -> dict[str, dict[str, Any]]:
    services: dict[str, dict[str, Any]] = _load(name)["services"]
    return services


def _bytes(value: object) -> int:
    m = _SIZE.match(str(value).strip().lower())
    assert m, f"unparseable size {value!r}"
    return int(m.group(1)) * _UNITS[m.group(2)]


def _seconds(value: object) -> int:
    m = re.fullmatch(r"(\d+)s", str(value).strip())
    assert m, f"duration {value!r} is not in whole seconds"
    return int(m.group(1))


def _networks(service: dict[str, Any]) -> set[str]:
    nets = service.get("networks")
    assert nets, "service has no explicit networks (it would land on the default network)"
    return set(nets)


def _from_images(dockerfile: Path) -> list[str]:
    images = []
    for line in dockerfile.read_text().splitlines():
        parts = line.split()
        if parts and parts[0].upper() == "FROM":
            images.append(parts[1])
    assert images, f"{dockerfile} has no FROM"
    return images


def _upstream_compose_images(name: str) -> list[str]:
    images = []
    for svc in _services(name).values():
        image = svc.get("image")
        if image and image not in LOCAL_IMAGES:
            images.append(image)
    return images


def _all_upstream_images() -> list[str]:
    refs = _from_images(API_DOCKERFILE) + _from_images(WEB_DOCKERFILE)
    for name in STACKS:
        refs += _upstream_compose_images(name)
    return sorted(set(refs))


def _split_ref(ref: str) -> tuple[str, str, str]:
    """(repository, tag, digest) for `repo:tag@sha256:...`."""
    name, _, digest = ref.partition("@")
    repo, _, tag = name.rpartition(":")
    return repo, tag, digest


# --- limits and privileges -----------------------------------------------------


@pytest.mark.parametrize("name", STACKS)
def test_every_service_has_memory_and_pid_limits(name: str) -> None:
    services = _services(name)
    assert set(services) == set(MIN_MEMORY), f"{name}: services changed; update this test"
    for svc_name, svc in services.items():
        where = f"{name}:{svc_name}"
        # One way to set limits. deploy.resources is honored by Compose v2 as
        # well, but two sources can disagree and Compose rejects a mismatch.
        assert "deploy" not in svc, where
        assert "mem_limit" in svc, where
        assert _bytes(svc["mem_limit"]) >= MIN_MEMORY[svc_name], where
        pids = svc.get("pids_limit")
        assert isinstance(pids, int) and pids >= 64, where


@pytest.mark.parametrize("name", STACKS)
def test_postgres_shm_fits_inside_its_memory_limit(name: str) -> None:
    pg = _services(name)["postgres"]
    assert _bytes(pg["shm_size"]) * 4 <= _bytes(pg["mem_limit"])


@pytest.mark.parametrize("name", STACKS)
def test_restart_policies(name: str) -> None:
    services = _services(name)
    for svc_name in LONG_RUNNING:
        assert services[svc_name]["restart"] == "unless-stopped", f"{name}:{svc_name}"
    assert services["migrate"]["restart"] == "no"


@pytest.mark.parametrize("name", STACKS)
def test_worker_overrides_the_api_image_healthcheck(name: str) -> None:
    # ownchart#109: the api Dockerfile's HEALTHCHECK curls :8000, which the
    # arq worker never serves, so without an override every worker shows
    # "(unhealthy)". The worker must probe its own heartbeat instead.
    hc = _services(name)["worker"].get("healthcheck")
    assert isinstance(hc, dict), f"{name}:worker has no healthcheck override"
    assert not hc.get("disable"), f"{name}:worker healthcheck is disabled"
    assert hc.get("test") == ["CMD", "python", "-m", "ownchart.workers.healthcheck"]
    assert ":8000" not in json.dumps(hc)
    for key in ("interval", "timeout", "start_period", "retries"):
        assert key in hc, f"{name}:worker healthcheck missing {key}"
    # Docker's timeout must exceed the probe's own Redis cap, or Docker kills
    # the probe before it can report; start_period must cover the first
    # heartbeat (written when arq connects to Redis).
    from ownchart.workers.healthcheck import OVERALL_TIMEOUT_SECONDS

    assert _seconds(hc["timeout"]) > OVERALL_TIMEOUT_SECONDS
    assert _seconds(hc["start_period"]) >= 30
    # Demo and self-host stacks run the same worker; keep them identical.
    assert hc == _services(STACKS[0])["worker"]["healthcheck"]


@pytest.mark.parametrize("name", STACKS)
def test_no_new_privileges_everywhere(name: str) -> None:
    for svc_name, svc in _services(name).items():
        assert "no-new-privileges:true" in svc.get("security_opt", []), f"{name}:{svc_name}"


@pytest.mark.parametrize("name", STACKS)
def test_app_containers_drop_all_capabilities(name: str) -> None:
    # They run as uid 1000 and need none. postgres/redis keep the defaults:
    # their entrypoints chown the data dir and step down to their own user.
    services = _services(name)
    for svc_name in APP_SERVICES:
        assert services[svc_name].get("cap_drop") == ["ALL"], f"{name}:{svc_name}"
        assert "cap_add" not in services[svc_name], f"{name}:{svc_name}"
        assert "privileged" not in services[svc_name], f"{name}:{svc_name}"


# --- networks --------------------------------------------------------------------


@pytest.mark.parametrize("name", STACKS)
def test_network_definitions(name: str) -> None:
    networks = _load(name)["networks"]
    assert set(networks) == {"edge", "data"}
    assert networks["data"] == {"internal": True}
    # edge keeps a route out for api/worker (Anthropic, EHR, Google, SMTP).
    assert not (networks["edge"] or {}).get("internal", False)


@pytest.mark.parametrize("name", STACKS)
def test_service_network_membership(name: str) -> None:
    services = _services(name)
    for svc_name, expected in EXPECTED_NETWORKS.items():
        svc = services[svc_name]
        assert _networks(svc) == expected, f"{name}:{svc_name}"
        assert "network_mode" not in svc, f"{name}:{svc_name}"
        assert "links" not in svc and "external_links" not in svc, f"{name}:{svc_name}"


@pytest.mark.parametrize("name", STACKS)
def test_api_trusts_the_web_hop_by_service_name(name: str) -> None:
    # ownchart#115: the api's socket peer is the web container. Without this
    # every browser shares one per-IP rate-limit bucket.
    services = _services(name)
    for svc_name in ("api", "worker"):
        env = services[svc_name]["environment"]
        # Default on; an explicitly empty value in .env turns it off.
        assert env["OWNCHART_TRUSTED_WEB_HOST"] == "${OWNCHART_TRUSTED_WEB_HOST-web}", (
            f"{name}:{svc_name}"
        )
    assert "web" in services


@pytest.mark.parametrize("name", STACKS)
def test_web_cannot_reach_the_data_tier(name: str) -> None:
    web = _services(name)["web"]
    assert "data" not in _networks(web)
    assert web["environment"]["OWNCHART_API_INTERNAL_URL"] == "http://api:8000"
    assert "OWNCHART_DATABASE_URL" not in web["environment"]
    assert "OWNCHART_REDIS_URL" not in web["environment"]


@pytest.mark.parametrize("name", STACKS)
def test_data_tier_publishes_no_host_ports(name: str) -> None:
    services = _services(name)
    for svc_name in ("postgres", "redis", "migrate", "worker"):
        assert "ports" not in services[svc_name], f"{name}:{svc_name}"


@pytest.mark.parametrize("name", STACKS)
def test_only_web_is_published_beyond_loopback(name: str) -> None:
    services = _services(name)
    for svc_name, svc in services.items():
        for port in svc.get("ports", []):
            text = str(port)
            if svc_name == "web":
                continue
            assert text.startswith("127.0.0.1:"), f"{name}:{svc_name} publishes {text}"
    # post-deploy-smoke.sh curls api /readyz on this loopback port.
    api_ports = services["api"]["ports"]
    assert len(api_ports) == 1 and api_ports[0].endswith(":8000")


def test_web_bind_address_is_configurable() -> None:
    # ownchart#125: a single-host operator sets OWNCHART_WEB_BIND=127.0.0.1 so
    # only the local proxy reaches web; unset keeps the remote-proxy hosts
    # (crosscut, levi) on all interfaces.
    services = _services("docker-compose.yml")
    assert services["web"]["ports"] == ["${OWNCHART_WEB_BIND:-0.0.0.0}:8800:3000"]


@pytest.mark.parametrize("name", STACKS)
def test_services_that_use_the_data_tier_are_on_it(name: str) -> None:
    services = _services(name)
    for svc_name in ("api", "worker", "migrate"):
        env = services[svc_name]["environment"]
        assert "@postgres:5432/" in env["OWNCHART_DATABASE_URL"], f"{name}:{svc_name}"
        assert "data" in _networks(services[svc_name]), f"{name}:{svc_name}"
    for svc_name in ("api", "worker"):
        assert services[svc_name]["environment"]["OWNCHART_REDIS_URL"].startswith(
            "redis://redis:6379"
        )


# --- pinned images ----------------------------------------------------------------


def test_every_upstream_image_is_pinned_by_version_and_digest() -> None:
    refs = _all_upstream_images()
    assert len(refs) >= 5, refs
    for ref in refs:
        assert _DIGEST.search(ref), f"{ref}: no sha256 digest"
        _repo, tag, _digest = _split_ref(ref)
        assert tag, f"{ref}: digest without a readable tag"
        assert tag != "latest" and "latest" not in tag.split("-"), ref
        assert _EXACT_VERSION.search(tag), f"{ref}: tag is not an exact x.y.z version"


def test_both_stacks_pin_the_same_upstream_images() -> None:
    base = _services("docker-compose.yml")
    demo = _services("docker-compose.demo.yml")
    for svc_name in ("postgres", "redis"):
        assert base[svc_name]["image"] == demo[svc_name]["image"], svc_name


def test_postgres_pin_names_its_base_os() -> None:
    # A Debian major change moves glibc and with it text collation, which
    # silently invalidates existing indexes. Keep the OS in the tag.
    _repo, tag, _digest = _split_ref(_services("docker-compose.yml")["postgres"]["image"])
    assert tag.endswith("-bookworm"), tag


def test_web_stages_share_one_node_image() -> None:
    images = _from_images(WEB_DOCKERFILE)
    assert len(images) == 3 and len(set(images)) == 1, images
    assert images[0].startswith("node:22."), images[0]


def test_api_builder_and_runtime_share_a_python_minor() -> None:
    # The venv built in the builder stage is copied into the runtime stage
    # and runs on the runtime's interpreter.
    builder, runtime = _from_images(API_DOCKERFILE)
    assert "python3.12-bookworm-slim" in builder, builder
    assert runtime.startswith("python:3.12.") and "-slim-bookworm@" in runtime, runtime


def test_images_override_only_names_our_own_images() -> None:
    # The GHCR tag policy (including the opt-in `latest` fallback) belongs to
    # ownchart#45; this override must not bring in unpinned upstream images.
    services = _services("docker-compose.images.yml")
    for svc_name, svc in services.items():
        assert svc["image"].startswith("ghcr.io/nickpdawson/ownchart-"), svc_name
        assert set(svc) == {"image"}, svc_name


# What the docker CLI needs to find its daemon and plugins, nothing else.
_DOCKER_ENV = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "XDG_RUNTIME_DIR")


# --- docker compose (CI runners have docker) --------------------------------------


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
@pytest.mark.parametrize(
    "files",
    [
        ["docker-compose.yml"],
        ["docker-compose.yml", "docker-compose.images.yml"],
        ["docker-compose.demo.yml"],
    ],
)
def test_compose_resolves_limits_and_networks(files: list[str], tmp_path: Path) -> None:
    env = tmp_path / "env"
    env.write_text("POSTGRES_PASSWORD=x\nSESSION_SECRET=x\nOWNCHART_TOKEN_DEK=x\n")
    args = ["docker", "compose"]
    for f in files:
        args += ["-f", str(INFRA / f)]
    args += ["--env-file", str(env), "config", "--format", "json"]
    # Only the env file, so a caller's OWNCHART_*_REF or POSTGRES_* cannot
    # change what is checked.
    clean_env = {k: os.environ[k] for k in _DOCKER_ENV if k in os.environ}
    probe = subprocess.run(  # noqa: S603
        ["docker", "compose", "version"],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=30,
        env=clean_env,
    )
    if probe.returncode != 0:
        pytest.skip("docker compose plugin not available")
    r = subprocess.run(args, capture_output=True, text=True, timeout=60, env=clean_env)  # noqa: S603
    assert r.returncode == 0, r.stderr
    cfg = json.loads(r.stdout)
    assert any(n.get("internal") is True for n in cfg["networks"].values())
    data_net = next(k for k, n in cfg["networks"].items() if n.get("internal") is True)
    assert data_net == "data"
    for svc_name, svc in cfg["services"].items():
        assert int(svc["mem_limit"]) >= MIN_MEMORY[svc_name], svc_name
        assert int(svc["pids_limit"]) >= 64, svc_name
        assert set(svc["networks"]) == EXPECTED_NETWORKS[svc_name], svc_name
        if svc_name in ("postgres", "redis"):
            assert not svc.get("ports"), svc_name


# --- registry check (opt-in, needs network) ---------------------------------------

_INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)


def _registry(repo: str) -> tuple[str, str, str]:
    """(registry base URL, token URL, repository path) for an image repository."""
    if repo.startswith("ghcr.io/"):
        path = repo.removeprefix("ghcr.io/")
        return "https://ghcr.io", f"https://ghcr.io/token?scope=repository:{path}:pull", path
    path = repo if "/" in repo else f"library/{repo}"
    token = f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{path}:pull"
    return "https://registry-1.docker.io", token, path


def _fetch_index(ref: str) -> tuple[str, dict[str, Any]]:
    repo, _tag, digest = _split_ref(ref)
    base, token_url, path = _registry(repo)
    with urllib.request.urlopen(token_url, timeout=20) as resp:  # noqa: S310
        token = json.load(resp)["token"]
    req = urllib.request.Request(  # noqa: S310
        f"{base}/v2/{path}/manifests/{digest}",
        headers={"Authorization": f"Bearer {token}", "Accept": ", ".join(_INDEX_TYPES)},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
        content_type = resp.headers.get("Content-Type", "")
        body: dict[str, Any] = json.load(resp)
    return content_type, body


@pytest.mark.skipif(
    os.environ.get("OWNCHART_VERIFY_IMAGE_DIGESTS") != "1",
    reason="set OWNCHART_VERIFY_IMAGE_DIGESTS=1 to check the digests against the registries",
)
@pytest.mark.parametrize("ref", _all_upstream_images() if _IN_REPO else [])
def test_digest_is_a_multi_arch_index(ref: str) -> None:
    content_type, index = _fetch_index(ref)
    assert content_type.split(";")[0] in _INDEX_TYPES, f"{ref}: {content_type}"
    platforms = {
        f"{m['platform']['os']}/{m['platform']['architecture']}"
        for m in index["manifests"]
        if "platform" in m
    }
    assert {"linux/amd64", "linux/arm64"} <= platforms, f"{ref}: {sorted(platforms)}"
