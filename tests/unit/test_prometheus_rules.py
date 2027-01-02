"""The HTTP and chat alert rules: the chart and the compose files agree, and alert.

The same ratios are written twice, in ``deploy/prometheus/`` for the compose
stack and in the Helm chart. A fix made to one copy only leaves the other paging
on healthy traffic, so the expressions are compared once their namespace, route
and window are taken out. What the rules do on real traffic is the business of
``deploy/prometheus/tests/*.test.yml``, run here when ``promtool`` is installed.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.unit.helm import DEFAULT_VALUES, REPO_ROOT, documents, load_yaml, render

RULES = REPO_ROOT / "deploy" / "prometheus"


def _plain() -> dict[str, dict[str, Any]]:
    return {
        rule.get("alert") or rule["record"]: rule
        for name in ("alert-rules.yml", "slo-rules.yml")
        for group in load_yaml(RULES / name)["groups"]
        for rule in group["rules"]
    }


def _chart_spec() -> dict[str, Any]:
    rendered = render("--set", "prometheusRule.enabled=true")
    (found,) = [doc for doc in documents(rendered) if doc["kind"] == "PrometheusRule"]
    spec: dict[str, Any] = found["spec"]
    return spec


def _chart() -> dict[str, dict[str, Any]]:
    return {
        rule["alert"]: rule
        for group in _chart_spec()["groups"]
        for rule in group["rules"]
    }


def _ratio(expr: str) -> str:
    """The ratio alone: no threshold, namespace, route filter, window or spacing."""
    expr = re.sub(r"\s+", "", expr)
    expr = re.sub(r'(?:namespace="[^"]*"|route!~"[^"]*"),?', "", expr)
    expr = re.sub(r"\[\w+\]", "[w]", expr).replace(",}", "}").replace("{}", "")
    bounded = re.fullmatch(r"\((.*)\)>[\d.]+", expr)
    return bounded[1] if bounded else expr


@pytest.mark.parametrize(
    ("alert", "records"),
    [
        (
            "BaselithcoreHttpErrorRatio",
            [f"slo:http_error_ratio:rate{w}" for w in ("5m", "30m", "1h", "6h")],
        ),
        (
            "BaselithcoreHttpLatencyHigh",
            [f"slo:http_latency_slow_ratio:rate{w}" for w in ("5m", "1h")],
        ),
        (
            "BaselithcoreChatFailureRatio",
            [f"slo:chat_failure_ratio:rate{w}" for w in ("5m", "1h")],
        ),
    ],
)
def test_the_chart_and_the_slo_rules_measure_the_same_ratio(
    alert: str, records: list[str]
) -> None:
    plain = _plain()
    ratios = {_ratio(plain[record]["expr"]) for record in records}
    assert ratios == {_ratio(_chart()[alert]["expr"])}


def test_both_error_alerts_share_one_threshold() -> None:
    chart = load_yaml(DEFAULT_VALUES)["prometheusRule"]["thresholds"]["httpErrorRatio"]
    assert f"> {chart}" in _plain()["HighErrorRate"]["expr"]


def test_both_chat_alerts_share_one_threshold_and_count_the_same_failures() -> None:
    thresholds = load_yaml(DEFAULT_VALUES)["prometheusRule"]["thresholds"]
    plain = _plain()["ChatFailureRatioHigh"]["expr"]
    assert set(re.findall(r"rate\w+ > ([\d.]+)", plain)) == {
        str(thresholds["chatFailureRatio"])
    }
    (counted,) = set(re.findall(r'reason!~"([^"]+)"', plain))
    assert f'reason!~"{counted}"' in _chart()["BaselithcoreChatFailureRatio"]["expr"]


def test_the_reasons_a_chat_alert_leaves_out_are_ones_the_code_writes() -> None:
    from baselith.core.orchestration.run_failure import (
        BUDGET_EXCEEDED,
        REQUEST_REFUSALS,
    )

    expr = _plain()["slo:chat_failure_ratio:rate5m"]["expr"]
    (left_out,) = re.findall(r'reason!~"([^"]+)"', expr)
    assert set(left_out.split("|")) == REQUEST_REFUSALS | {BUDGET_EXCEEDED, "conflict"}


def test_the_chart_ratio_alerts_outlast_their_window() -> None:
    """What keeps one failed or slow request on a quiet deployment from firing."""
    chart = _chart()
    for alert in (
        "BaselithcoreHttpErrorRatio",
        "BaselithcoreHttpLatencyHigh",
        "BaselithcoreChatFailureRatio",
    ):
        (window,) = set(re.findall(r"\[(\d+)m\]", chart[alert]["expr"]))
        assert int(chart[alert]["for"].removesuffix("m")) > int(window), alert


def test_the_memory_alert_measures_against_the_compose_limit() -> None:
    api = load_yaml(REPO_ROOT / "compose.prod.yaml")["services"]["api"]
    assert api["deploy"]["resources"]["limits"]["memory"] == "4G"
    assert "/ (4 * 1024 * 1024 * 1024)" in _plain()["HighMemoryUsage"]["expr"]


@pytest.mark.parametrize(
    "name", sorted(path.name for path in (RULES / "tests").glob("*.test.yml"))
)
def test_the_rules_on_traffic(name: str, tmp_path: Path) -> None:
    promtool = shutil.which("promtool")
    if promtool is None:
        pytest.skip("promtool binary not available")
    rules = tmp_path / "rules"
    shutil.copytree(RULES, rules)
    (rules / "tests" / "helm-rules.yml").write_text(
        yaml.safe_dump(_chart_spec()), encoding="utf-8"
    )
    result = subprocess.run(
        [promtool, "test", "rules", str(rules / "tests" / name)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
