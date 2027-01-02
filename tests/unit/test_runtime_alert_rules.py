"""The alerts on the queue, the pool, the breakers, the outbox and crash recovery.

They are written twice, for Prometheus alone and in the Helm chart, and must stay the
same rule. When each fires, and when it must not, is in
``deploy/prometheus/tests/runtime-rules.test.yml``, which
``tests/unit/test_prometheus_rules.py`` runs where ``promtool`` is installed.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from tests.unit.helm import DEFAULT_VALUES, REPO_ROOT, documents, load_yaml, render

pytestmark = pytest.mark.unit

RULES = REPO_ROOT / "deploy" / "prometheus"
ALERTS = {
    "QueueStalled",
    "QueueStatsUnavailable",
    "DbPoolWaiting",
    "CircuitBreakerOpen",
    "WebhookOutboxDead",
    "RunEventsBridgeDown",
    "RunResumeExhausted",
}


def _plain() -> dict[str, dict[str, Any]]:
    groups = load_yaml(RULES / "alert-rules.yml")["groups"]
    (group,) = [g for g in groups if g["name"] == "baselith-core-runtime"]
    return {rule["alert"]: rule for rule in group["rules"]}


def _chart(*args: str) -> dict[str, dict[str, Any]]:
    """The chart's group, with its prefix taken out of the names."""
    rendered = documents(render("--set", "prometheusRule.enabled=true", *args))
    (found,) = [doc for doc in rendered if doc["kind"] == "PrometheusRule"]
    return {
        rule["alert"].removeprefix("Baselithcore"): rule
        for group in found["spec"]["groups"]
        if group["name"].endswith("-runtime")
        for rule in group["rules"]
    }


def _expression(rule: dict[str, Any]) -> str:
    """Without the namespace, which only the chart knows, and the spacing."""
    expr = re.sub(r'namespace="[^"]*",?', "", rule["expr"])
    return re.sub(r"\s+", "", expr).replace("{}", "")


@pytest.mark.parametrize("alert", sorted(ALERTS))
def test_the_chart_and_the_plain_rules_are_one_rule(alert: str) -> None:
    plain, chart = _plain()[alert], _chart()[alert]
    assert _expression(plain) == _expression(chart)
    assert plain["for"] == chart["for"]
    assert plain["labels"] == chart["labels"]


def test_both_have_the_same_alerts() -> None:
    assert set(_plain()) == set(_chart()) == ALERTS


def test_each_chart_expression_stays_in_its_namespace() -> None:
    for alert, rule in _chart().items():
        series = re.findall(r"(?:baselith|mas)_\w+(\{[^}]*\})?", rule["expr"])
        assert series and all('namespace="default"' in s for s in series), alert


def test_an_operator_can_turn_each_one_off() -> None:
    (key,) = [k for k in load_yaml(DEFAULT_VALUES)["prometheusRule"] if "isabled" in k]
    off = ",".join(f"Baselithcore{alert}" for alert in sorted(ALERTS))
    assert _chart("--set", f"prometheusRule.{key}={{{off}}}") == {}


def test_every_alert_is_seen_to_fire_and_not_to() -> None:
    """A rule without both cases in the promtool file is a rule nobody tried."""
    tests = load_yaml(RULES / "tests" / "runtime-rules.test.yml")["tests"]
    fires: set[str] = set()
    silent = 0
    for case in tests:
        for check in case["promql_expr_test"]:
            silent += not check["exp_samples"]
            for sample in check["exp_samples"]:
                fires |= set(re.findall(r'alertname="(\w+)"', sample["labels"]))
    assert fires == ALERTS | {f"Baselithcore{alert}" for alert in ALERTS}
    assert silent >= len(ALERTS)
