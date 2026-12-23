"""Chart scaling and readiness: probes, the connection budget, in-flight KEDA.

Each test stands in for something a cluster would show only under load or at
rollout time: a pod that took ten seconds longer than it had to to become
Ready, a deployment that scales to a size PostgreSQL cannot serve, an
autoscaler that watches CPU while every request waits on an LLM.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from tests.unit.helm import CHART_DIR, DEFAULT_VALUES, containers, documents, load_yaml
from tests.unit.helm import render as _render

KEDA = (
    "--set",
    "autoscaling.keda.enabled=true",
    "--set",
    "autoscaling.keda.prometheus.serverAddress=http://prom.monitoring.svc:9090",
)


def _api(rendered: str) -> dict:
    return next(
        d
        for d in documents(rendered)
        if d["kind"] == "Deployment" and "worker" not in d["metadata"]["name"]
    )


def _kinds(rendered: str, kind: str) -> list[dict]:
    return [d for d in documents(rendered) if d["kind"] == kind]


def _notes(*args: str) -> str:
    """The NOTES.txt a ``helm install`` would print (no cluster needed)."""
    helm = shutil.which("helm")
    if helm is None:  # pragma: no cover — depends on the host toolchain
        pytest.skip("helm binary not available")
    result = subprocess.run(
        [helm, "install", "release", str(CHART_DIR), "--dry-run=client", *args],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout.split("NOTES:", 1)[1]


# --- probes -----------------------------------------------------------------


def test_the_startup_budget_is_still_five_minutes_with_a_faster_probe() -> None:
    probe = load_yaml(DEFAULT_VALUES)["startupProbe"]

    assert probe["periodSeconds"] <= 2
    assert probe["periodSeconds"] * probe["failureThreshold"] >= 300


def test_a_pod_is_checked_for_readiness_as_soon_as_it_has_started() -> None:
    api = containers(_api(_render()))[0]

    readiness = api["readinessProbe"]
    assert readiness["initialDelaySeconds"] == 0
    assert readiness["periodSeconds"] <= 5
    # Liveness is the probe that kills the pod: it stays conservative.
    liveness = api["livenessProbe"]
    assert liveness["initialDelaySeconds"] >= 20
    assert liveness["periodSeconds"] >= 15
    assert liveness["failureThreshold"] >= 3


# --- the default scaler is untouched -------------------------------------------


def test_cpu_hpa_remains_the_default() -> None:
    out = _render()

    assert not _kinds(out, "ScaledObject") or all(
        "worker" in d["metadata"]["name"] for d in _kinds(out, "ScaledObject")
    )
    (hpa,) = _kinds(out, "HorizontalPodAutoscaler")
    assert hpa["spec"]["metrics"][0]["resource"]["name"] == "cpu"


# --- in-flight scaling -------------------------------------------------------------


def test_in_flight_scaling_replaces_the_hpa_with_a_scaledobject() -> None:
    out = _render(*KEDA)

    assert _kinds(out, "HorizontalPodAutoscaler") == []
    (scaled,) = [
        d for d in _kinds(out, "ScaledObject") if "worker" not in d["metadata"]["name"]
    ]
    assert scaled["spec"]["minReplicaCount"] == 2
    assert scaled["spec"]["maxReplicaCount"] == 10
    assert scaled["spec"]["scaleTargetRef"]["name"] == _api(out)["metadata"]["name"]
    triggers = {t["type"]: t for t in scaled["spec"]["triggers"]}
    assert triggers["cpu"]["metadata"]["value"] == "70"  # the safety net stays
    prom = triggers["prometheus"]["metadata"]
    assert prom["serverAddress"] == "http://prom.monitoring.svc:9090"
    assert prom["threshold"] == "20"
    assert "http_requests_in_progress" in prom["query"]
    assert f'service="{_api(out)["metadata"]["name"]}"' in prom["query"]


def test_the_scaledobject_keeps_the_cold_start_shaped_scaling_behaviour() -> None:
    out = _render(*KEDA)
    (scaled,) = [
        d for d in _kinds(out, "ScaledObject") if "worker" not in d["metadata"]["name"]
    ]

    behavior = scaled["spec"]["advanced"]["horizontalPodAutoscalerConfig"]["behavior"]
    assert behavior == load_yaml(DEFAULT_VALUES)["autoscaling"]["behavior"]


def test_the_query_and_the_threshold_can_be_overridden() -> None:
    out = _render(
        *KEDA,
        "--set-string",
        "autoscaling.keda.prometheus.query=sum(my_inflight)",
        "--set",
        "autoscaling.keda.inFlightPerReplica=50",
        "--set",
        "autoscaling.keda.prometheus.authenticationRef=prom-auth",
        "--set",
        "autoscaling.targetCPUUtilizationPercentage=null",
    )
    (scaled,) = [
        d for d in _kinds(out, "ScaledObject") if "worker" not in d["metadata"]["name"]
    ]

    triggers = scaled["spec"]["triggers"]
    assert [t["type"] for t in triggers] == ["prometheus"]  # no CPU trigger
    assert triggers[0]["metadata"]["query"] == "sum(my_inflight)"
    assert triggers[0]["metadata"]["threshold"] == "50"
    assert triggers[0]["authenticationRef"] == {"name": "prom-auth"}


def test_the_replica_field_stays_unset_under_the_scaledobject() -> None:
    """KEDA/HPA own the replica count; the Deployment must not fight it."""
    assert "replicas" not in _api(_render(*KEDA))["spec"]


def test_in_flight_scaling_without_a_prometheus_address_is_refused() -> None:
    with pytest.raises(AssertionError, match="serverAddress"):
        _render("--set", "autoscaling.keda.enabled=true")


def test_in_flight_scaling_without_autoscaling_is_refused() -> None:
    with pytest.raises(AssertionError, match="autoscaling.enabled"):
        _render(*KEDA, "--set", "autoscaling.enabled=false")


# --- the connection budget -----------------------------------------------------------


def test_the_default_scale_out_is_called_out_against_postgres_default() -> None:
    notes = _notes()

    assert "PostgreSQL connection budget" in notes
    assert "200 connections" in notes  # 10 pods x 1 worker x 20
    assert "97" in notes  # 100 less the 3 superuser-reserved


def test_a_pool_that_fits_is_not_warned_about() -> None:
    assert "connection budget" not in _notes("--set", "database.poolMaxSize=9")


def test_a_bigger_server_silences_the_warning() -> None:
    assert "connection budget" not in _notes("--set", "database.maxConnections=400")


def test_workers_and_queue_pods_are_counted() -> None:
    notes = _notes(
        "--set",
        "database.poolMaxSize=10",
        "--set",
        "webConcurrency=2",
        "--set",
        "autoscaling.maxReplicas=4",
        "--set",
        "worker.enabled=true",
        "--set",
        "worker.replicaCount=3",
    )

    # (4 pods x 2 workers + 3 queue pods) x 10 = 110 > 97
    assert "110 connections" in notes
    assert "3 queue worker pod(s)" in notes


def test_a_fixed_replica_count_is_used_when_autoscaling_is_off() -> None:
    notes = _notes("--set", "autoscaling.enabled=false", "--set", "replicaCount=6")

    assert "120 connections" in notes  # 6 x 1 x 20


def test_the_pool_size_value_reaches_the_pods_only_when_set() -> None:
    def pool(out: str) -> str | None:
        config = next(
            d
            for d in _kinds(out, "ConfigMap")
            if d["metadata"]["name"].endswith("-config")
        )
        return config["data"].get("DB_POOL_MAX_SIZE")

    assert pool(_render()) is None  # default: the ConfigMap is unchanged
    assert pool(_render("--set", "database.poolMaxSize=8")) == "8"
    explicit = _render(
        "--set", "database.poolMaxSize=8", "--set-string", "config.DB_POOL_MAX_SIZE=5"
    )
    assert pool(explicit) == "5"  # an explicit config key wins


def test_the_production_overlay_halves_its_demand_and_still_says_what_it_needs() -> (
    None
):
    overlay = ("-f", str(CHART_DIR / "values-production.yaml"))

    assert "220 connections" in _notes(*overlay)  # (20 x 1 + 2) x 10
    assert "connection budget" not in _notes(
        *overlay, "--set", "database.maxConnections=300"
    )
