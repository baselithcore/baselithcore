"""The files the monitoring services read are mounted where they look for them."""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.unit.helm import REPO_ROOT, load_yaml

pytestmark = pytest.mark.unit

CONFIG = "/etc/prometheus/prometheus.yml"


def _mounts(service: dict[str, Any]) -> dict[str, str]:
    """Container path -> repository path of each bind mount."""
    pairs = (volume.split(":") for volume in service.get("volumes", []))
    return {pair[1]: pair[0] for pair in pairs if pair[0].startswith("./")}


def _stacks_with_prometheus() -> list[str]:
    return [
        path.name
        for path in sorted(REPO_ROOT.glob("compose*.yaml"))
        if "prometheus" in (load_yaml(path).get("services") or {})
    ]


def _files_behind(path: str, mounts: dict[str, str]) -> list[Path]:
    """The repository files a container path, or a pattern of them, stands for."""
    found = []
    for target, source in mounts.items():
        mounted = REPO_ROOT / source
        inside = [(target, mounted)]
        if mounted.is_dir():
            inside = [(f"{target}/{item.name}", item) for item in mounted.iterdir()]
        found += [item for name, item in inside if fnmatch.fnmatch(name, path)]
    return found


@pytest.fixture(params=_stacks_with_prometheus())
def compose(request: pytest.FixtureRequest) -> dict[str, Any]:
    loaded: dict[str, Any] = load_yaml(REPO_ROOT / request.param)
    return loaded


def test_the_production_stack_is_one_of_those_checked() -> None:
    assert "compose.prod.yaml" in _stacks_with_prometheus()


def test_prometheus_finds_every_rule_file_it_cites(compose: dict[str, Any]) -> None:
    mounts = _mounts(compose["services"]["prometheus"])
    config = load_yaml(REPO_ROOT / mounts[CONFIG])
    assert config["rule_files"]
    loaded = {
        file.name
        for path in config["rule_files"]
        for file in _files_behind(path, mounts)
    }
    shipped = {file.name for file in (REPO_ROOT / "deploy/prometheus").glob("*.yml")}
    assert loaded == shipped, "Prometheus does not load every rule of the repository"


def test_prometheus_finds_the_password_it_scrapes_with(compose: dict[str, Any]) -> None:
    service = compose["services"]["prometheus"]
    mounts = _mounts(service)
    config = load_yaml(REPO_ROOT / mounts[CONFIG])
    for job in config["scrape_configs"]:
        if "basic_auth" not in job:
            continue
        path = job["basic_auth"]["password_file"]
        targets = {
            item["target"]: item["source"] for item in service.get("configs", [])
        }
        if path in targets:
            # A default, so that the stack still starts when nobody set one.
            content = compose["configs"][targets[path]]["content"]
            assert content == "${METRICS_PASSWORD:-}"
        else:
            # A folder of the host, where the operator writes the file.
            assert any(path.startswith(f"{target}/") for target in mounts)


def test_prometheus_scrapes_with_the_credential_that_opens_nothing_else() -> None:
    from baselith.core.config.security import SecurityConfig

    config = load_yaml(REPO_ROOT / "prometheus.yml")
    (job,) = [j for j in config["scrape_configs"] if j["job_name"] == "baselith-core"]
    default = SecurityConfig.model_fields["metrics_username"].default
    assert job["basic_auth"]["username"] == default


def _datasources(node: Any) -> Iterator[dict[str, Any]]:
    """Every ``datasource`` object of a dashboard, at any depth."""
    if isinstance(node, dict):
        source = node.get("datasource")
        if isinstance(source, dict):
            yield source
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            yield from _datasources(item)


def test_the_dashboards_name_a_datasource_that_is_provisioned() -> None:
    grafana = REPO_ROOT / "grafana"
    sources = load_yaml(grafana / "provisioning/datasources/datasources.yml")
    provisioned = {source.get("uid") for source in sources["datasources"]}
    used = {
        source.get("uid")
        for path in (grafana / "dashboards").glob("**/*.json")
        for source in _datasources(json.loads(path.read_text("utf-8")))
        if source.get("type") != "grafana"  # built into Grafana, never provisioned
    }
    assert used and used <= provisioned
