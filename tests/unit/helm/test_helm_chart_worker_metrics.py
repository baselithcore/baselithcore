"""What the jobs count reaches Prometheus, in the cluster and in the Compose stacks.

The worker serves it, and nothing else does: a port that is not declared, not let
through or not scraped loses every metric of the work done in the queue.
"""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from tests.unit.helm import (
    DEFAULT_VALUES,
    PRODUCTION_VALUES,
    REPO_ROOT,
    containers,
    documents,
    load_yaml,
    render,
)

pytestmark = pytest.mark.unit

SCRAPED = ("--set", "serviceMonitor.enabled=true", "--set", "worker.enabled=true")
PORT = load_yaml(DEFAULT_VALUES)["worker"]["metrics"]["port"]


def _one(rendered: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    (found,) = [
        doc
        for doc in rendered
        if doc["kind"] == kind and doc["metadata"]["name"].endswith(name)
    ]
    return found


def _env(container: dict[str, Any]) -> dict[str, str]:
    return {item["name"]: item.get("value", "") for item in container["env"]}


def test_the_monitor_scrapes_the_port_the_worker_serves() -> None:
    rendered = documents(render(*SCRAPED))
    deployment = _one(rendered, "Deployment", "-worker")
    monitor = _one(rendered, "PodMonitor", "-worker")

    (worker,) = containers(deployment)
    assert worker["ports"] == [
        {"name": "metrics", "containerPort": PORT, "protocol": "TCP"}
    ]
    assert _env(worker)["TASK_QUEUE_METRICS_PORT"] == str(PORT)
    (endpoint,) = monitor["spec"]["podMetricsEndpoints"]
    assert (endpoint["port"], endpoint["path"]) == ("metrics", "/metrics")
    wanted = monitor["spec"]["selector"]["matchLabels"].items()
    assert wanted <= deployment["spec"]["template"]["metadata"]["labels"].items()


def test_it_does_not_scrape_the_api_through_the_same_monitor() -> None:
    rendered = documents(render(*SCRAPED))
    monitor = _one(rendered, "PodMonitor", "-worker")
    wanted = monitor["spec"]["selector"]["matchLabels"].items()
    matched = [
        doc["metadata"]["name"]
        for doc in rendered
        if doc["kind"] in ("Deployment", "StatefulSet")
        and wanted <= doc["spec"]["template"]["metadata"]["labels"].items()
    ]
    assert matched == ["release-baselithcore-worker"]


def test_the_files_are_on_a_volume_the_container_can_write() -> None:
    rendered = documents(render(*SCRAPED))
    deployment = _one(rendered, "Deployment", "-worker")
    (worker,) = containers(deployment)
    directory = _env(worker)["PROMETHEUS_MULTIPROC_DIR"]
    (mount,) = [m for m in worker["volumeMounts"] if m["mountPath"] == directory]
    (volume,) = [
        v
        for v in deployment["spec"]["template"]["spec"]["volumes"]
        if v["name"] == mount["name"]
    ]
    assert "emptyDir" in volume


def test_it_scrapes_with_the_same_credential_as_the_api() -> None:
    rendered = documents(
        render(*SCRAPED, "--set", "serviceMonitor.basicAuth.secretName=scrape")
    )
    (api,) = _one(rendered, "ServiceMonitor", "")["spec"]["endpoints"]
    (worker,) = _one(rendered, "PodMonitor", "-worker")["spec"]["podMetricsEndpoints"]
    assert worker["basicAuth"] == api["basicAuth"]
    assert worker["basicAuth"]["password"]["name"] == "scrape"


@pytest.mark.parametrize(
    "off",
    ["serviceMonitor.enabled", "worker.metrics.enabled", "worker.enabled"],
)
def test_no_port_is_open_for_nobody(off: str) -> None:
    rendered = render(*SCRAPED, "--set", f"{off}=false")
    assert "TASK_QUEUE_METRICS_PORT" not in rendered
    assert "kind: PodMonitor" not in rendered


def test_the_network_policy_lets_the_same_peers_through() -> None:
    def ports(*args: str) -> list[int]:
        rendered = documents(render("-f", str(PRODUCTION_VALUES), *args))
        policies = [doc for doc in rendered if doc["kind"] == "NetworkPolicy"]
        return [
            port["port"]
            for policy in policies
            for rule in policy["spec"].get("ingress", [])
            for port in rule.get("ports", [])
        ]

    assert PORT in ports(*SCRAPED)
    assert PORT not in ports(*SCRAPED, "--set", "worker.metrics.enabled=false")


@pytest.mark.parametrize("port", ["0", "70000", "metrics"])
def test_a_port_that_cannot_be_one_is_refused(port: str) -> None:
    import shutil

    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm binary not available")
    chart = REPO_ROOT / "deploy" / "helm" / "baselithcore"
    refused = subprocess.run(
        [helm, "template", "r", str(chart), "--set", f"worker.metrics.port={port}"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert refused.returncode != 0
    assert "metrics" in refused.stderr


@pytest.mark.parametrize("name", ["compose.yaml", "compose.prod.yaml"])
def test_prometheus_reaches_the_worker_of_the_compose_stacks(name: str) -> None:
    worker = load_yaml(REPO_ROOT / name)["services"]["worker"]
    env = dict(line.split("=", 1) for line in worker["environment"] if "=" in line)
    config = load_yaml(REPO_ROOT / "prometheus.yml")
    jobs = {job["job_name"]: job for job in config["scrape_configs"]}

    # Looked up, so that each worker of a scaled stack is a target of its own.
    (found,) = jobs["baselith-worker"]["dns_sd_configs"]
    assert (found["names"], found["type"]) == (["worker"], "A")
    assert str(found["port"]) == env["TASK_QUEUE_METRICS_PORT"]
    assert env["PROMETHEUS_MULTIPROC_DIR"]
    # The api's credential, and a port nobody outside the stack can reach.
    assert (
        jobs["baselith-worker"]["basic_auth"] == (jobs["baselith-core"]["basic_auth"])
    )
    assert "ports" not in worker
