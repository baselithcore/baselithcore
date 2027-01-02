"""The chart's pods must be able to stop each other's runs."""

from __future__ import annotations

import pytest
import yaml

from tests.unit import test_helm_chart as chart

pytestmark = [pytest.mark.unit]


@pytest.mark.parametrize("values", [(), ("-f", str(chart.PRODUCTION_VALUES))])
def test_api_and_worker_pods_are_on_the_same_run_control_channel(
    values: tuple[str, ...],
) -> None:
    docs = [
        doc
        for doc in yaml.safe_load_all(
            chart.TestChartRenders._render(*values, "--set", "worker.enabled=true")
        )
        if doc
    ]
    bridged = {
        doc["metadata"]["name"]
        for doc in docs
        if doc["kind"] == "ConfigMap"
        and doc["data"].get("BASELITH_RUN_EVENTS_BRIDGE") == "redis"
    }
    pods = {
        doc["metadata"]["name"]: {
            source["configMapRef"]["name"]
            for container in doc["spec"]["template"]["spec"]["containers"]
            for source in container.get("envFrom", [])
            if "configMapRef" in source
        }
        for doc in docs
        if doc["kind"] == "Deployment"
    }
    assert len(pods) >= 2, pods
    assert all(sources & bridged for sources in pods.values()), pods
