"""What the compose stacks need to start, and to keep their data.

Each assertion stands in for something only a running stack shows: a gateway
that exits on its first `chown`, an API that refuses to boot without a token
identity, a gateway answering 502 after the API moved to a new address, and a
data volume mounted where the image never writes.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from baselith.core.cli.commands import init_templates
from baselith.core.cli.templates import docker_runtime

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE_PROD = REPO_ROOT / "compose.prod.yaml"
NGINX_CONF = REPO_ROOT / "deploy" / "nginx" / "nginx.conf"
ENV_PRODUCTION = REPO_ROOT / "configs" / ".env.production"
PREFLIGHT = REPO_ROOT / "scripts" / "prod-preflight.sh"

#: ``FALKORDB_DATA_PATH`` of the image: its entrypoint passes it to Redis as
#: ``--dir``, so nothing is ever written under ``/data``.
FALKORDB_DATA = "/var/lib/falkordb/data"

COMPOSE_FILES = (
    "compose.yaml",
    "compose.prod.yaml",
    "docker-compose.core.yml",
    "templates/baselith-core-template/docker-compose.yml",
    "templates/rag-system/docker-compose.yml",
)


def _service(name: str) -> dict:
    services = yaml.safe_load(COMPOSE_PROD.read_text(encoding="utf-8"))["services"]
    return services[name]


def _directives() -> str:
    return "\n".join(
        line
        for line in NGINX_CONF.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )


@pytest.mark.parametrize("path", COMPOSE_FILES)
def test_falkordb_keeps_its_data_on_a_volume(path: str) -> None:
    document = yaml.safe_load((REPO_ROOT / path).read_text(encoding="utf-8"))
    stores = [
        service
        for service in document["services"].values()
        if str(service.get("image", "")).startswith("falkordb/")
    ]
    assert stores, f"{path} no longer runs FalkorDB: drop it from COMPOSE_FILES"
    for service in stores:
        mounts = dict(reversed(v.split(":")[:2]) for v in service["volumes"])
        assert mounts.get(FALKORDB_DATA) in document["volumes"], path


@pytest.mark.parametrize(
    "path", sorted(p.name for p in REPO_ROOT.glob("*compose*.y*ml"))
)
def test_a_worker_and_its_api_are_on_the_same_run_control_channel(path: str) -> None:
    """A run in the worker can be cancelled only if both processes are on it."""
    services = yaml.safe_load((REPO_ROOT / path).read_text(encoding="utf-8"))[
        "services"
    ]
    bundled = any("falkordb" in str(s.get("image", "")) for s in services.values())
    if not (bundled and {"api", "worker"} <= services.keys()):
        assert path not in ("compose.yaml", "compose.prod.yaml")
        return  # an overlay on one of those, or a stack without a worker
    for name in ("api", "worker"):
        assert (
            "BASELITH_RUN_EVENTS_BRIDGE=${BASELITH_RUN_EVENTS_BRIDGE-redis}"
            in services[name]["environment"]
        ), name


@pytest.mark.parametrize("module", [init_templates, docker_runtime])
def test_the_scaffolded_stacks_keep_their_data_too(module) -> None:
    source = Path(module.__file__).read_text(encoding="utf-8")
    assert source.count("image: falkordb/") == source.count(f":{FALKORDB_DATA}\n")


def test_the_gateway_can_prepare_its_temp_directories() -> None:
    gateway = next(
        s
        for s in yaml.safe_load(COMPOSE_PROD.read_text(encoding="utf-8"))[
            "services"
        ].values()
        if str(s.get("image", "")).startswith("nginx:")
    )
    assert gateway["cap_drop"] == ["ALL"]
    assert set(gateway["cap_add"]) == {
        "NET_BIND_SERVICE",
        "SETGID",
        "SETUID",
        "CHOWN",
    }


@pytest.mark.parametrize("name", ["api", "worker"])
def test_the_app_is_given_the_url_its_tokens_are_bound_to(name: str) -> None:
    env = dict(item.split("=", 1) for item in _service(name)["environment"])
    assert env["APP_BASE_URL"].startswith("${APP_BASE_URL:?")


def test_the_env_template_never_blanks_the_token_identity() -> None:
    """``JWT_ISSUER=`` is not "unset": it stops the value being derived."""
    lines = ENV_PRODUCTION.read_text(encoding="utf-8").splitlines()
    assert "APP_BASE_URL=${APP_BASE_URL:-}" in lines
    assert not [x for x in lines if re.match(r"JWT_(ISSUER|AUDIENCE)=\s*$", x)]
    assert "\n  APP_BASE_URL\n" in PREFLIGHT.read_text(encoding="utf-8")


def test_the_api_looks_for_the_database_compose_creates() -> None:
    """Unset, the app looks for `baselith` as `baselith`; compose creates another."""
    lines = ENV_PRODUCTION.read_text(encoding="utf-8").splitlines()
    created = dict(
        item.split("=", 1)
        for item in _service("postgres")["environment"]
        if "=" in item
    )
    assert f"DB_NAME={created['POSTGRES_DB']}" in lines
    assert f"DB_USER={created['POSTGRES_USER']}" in lines


def test_the_append_only_file_is_opt_in() -> None:
    """On by default it would empty every volume that only holds a snapshot."""
    args = next(
        item
        for item in _service("falkordb")["environment"]
        if item.startswith("REDIS_ARGS=")
    )
    assert args.endswith(" --appendonly ${REDIS_APPENDONLY:-no}")


def test_the_gateway_follows_the_api_to_a_new_address() -> None:
    code = _directives()
    assert "resolver 127.0.0.11" in code
    upstream = code[code.index("upstream backend_api {") :].split("}", 1)[0]
    assert "server api:8000 resolve;" in upstream
    assert re.search(r"\bzone backend_api \d+k;", upstream)


def test_the_default_location_passes_the_no_buffering_header_on() -> None:
    location = _directives().split("location / {", 1)[1].split("}", 1)[0]
    assert "proxy_pass_header X-Accel-Buffering;" in location


def test_a_source_archive_keeps_the_tests_a_plugin_was_signed_with() -> None:
    """They are part of the tree ``integrity_sha256`` covers, so the exclusion
    of the repository's own ``tests/`` has to be anchored at the root."""
    rules = [
        line.split()[0]
        for line in (REPO_ROOT / ".gitattributes")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.endswith(" export-ignore")
    ]
    assert "/tests/" in rules
    assert not [r for r in rules if r.endswith("/") and not r.startswith("/")]


def test_a_full_redis_evicts_before_the_container_is_killed() -> None:
    """``maxmemory`` counts data only; the container limit counts everything.

    With the two equal, the kernel ends the process before Redis evicts a key.
    """
    compose = yaml.safe_load((REPO_ROOT / "compose.yaml").read_text(encoding="utf-8"))
    redis = compose["services"]["redis"]
    args = next(a for a in redis["environment"] if a.startswith("REDIS_ARGS="))
    maxmemory = re.search(r"--maxmemory (\d+)mb", args)
    assert maxmemory is not None
    limit = redis["deploy"]["resources"]["limits"]["memory"]
    units = {"M": 1, "G": 1024}
    assert int(limit[:-1]) * units[limit[-1]] >= 2 * int(maxmemory[1])
