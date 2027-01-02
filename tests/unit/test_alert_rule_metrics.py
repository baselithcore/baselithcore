"""Every metric an alert rule reads is one the code registers AND emits.

An alert on a series nothing produces never fires, and nothing says so: in
PromQL an absent series is an empty vector, which compares as "not firing".
Two shipped Helm alerts (LLM error ratio, LLM served by fallback) divided by
``mas_llm_requests_total`` (registered, incremented nowhere) for exactly that
reason. ``scripts/check_metric_names.py`` is the gate, over the rule files, the
chart template and the dashboards as they are written; these tests run the same
comparison on the *rendered* chart, and pin what the LLM alerts divide by.
"""

from __future__ import annotations

from functools import cache
from pathlib import Path

import pytest
import yaml

from scripts.check_metric_names import (
    EXTERNAL_PREFIXES,
    PROMETHEUS_SERIES,
    Metric,
    is_emitted,
    metric_names,
    read_sources,
    registered_metrics,
)
from tests.unit.helm import REPO_ROOT, documents, render

COMPOSE_RULE_FILES = sorted((REPO_ROOT / "deploy" / "prometheus").glob("*.yml"))

_sources = cache(read_sources)


@cache
def _registered() -> dict[str, Metric]:
    return registered_metrics(_sources())


def _helm_exprs() -> dict[str, str]:
    rendered = render(
        "--set",
        "prometheusRule.enabled=true",
        "--set",
        "worker.enabled=true",
        "--set",
        "migrations.enabled=true",
        "--set",
        "backup.enabled=true",
    )
    (rule_object,) = [
        doc for doc in documents(rendered) if doc["kind"] == "PrometheusRule"
    ]
    return {
        rule["alert"]: rule["expr"]
        for group in rule_object["spec"]["groups"]
        for rule in group["rules"]
    }


def _compose_exprs(path: Path) -> dict[str, str]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    return {
        rule.get("alert") or rule["record"]: rule["expr"]
        for group in doc["groups"]
        for rule in group["rules"]
    }


def _dead_references(exprs: dict[str, str]) -> list[str]:
    registered = _registered()
    recorded = {name for name in exprs if ":" in name}  # recording-rule outputs
    problems = []
    for rule, expr in exprs.items():
        for name in sorted(metric_names(expr)):
            if (
                name.startswith(EXTERNAL_PREFIXES)
                or name in PROMETHEUS_SERIES
                or name in recorded
            ):
                continue
            metric = registered.get(name)
            if metric is None:
                problems.append(f"{rule}: {name} is registered nowhere under baselith/")
            elif not is_emitted(metric, _sources()):
                problems.append(f"{rule}: {name} ({metric.binding}) is never emitted")
    return problems


def test_every_helm_alert_reads_an_emitted_metric() -> None:
    exprs = _helm_exprs()
    assert {"BaselithcoreLlmErrorRatio", "BaselithcoreLlmServedByFallback"} <= set(
        exprs
    )
    assert _dead_references(exprs) == []


@pytest.mark.parametrize("path", COMPOSE_RULE_FILES, ids=lambda p: p.name)
def test_every_compose_rule_reads_an_emitted_metric(path: Path) -> None:
    assert _dead_references(_compose_exprs(path)) == []


def test_the_llm_alerts_divide_by_calls_that_are_counted() -> None:
    exprs = _helm_exprs()
    errors = metric_names(exprs["BaselithcoreLlmErrorRatio"])
    assert errors == {
        "mas_llm_errors_total",
        "gen_ai_client_operation_duration_seconds_count",
    }
    fallback = metric_names(exprs["BaselithcoreLlmServedByFallback"])
    assert fallback == {
        "mas_llm_fallback_served_total",
        "gen_ai_client_operation_duration_seconds_count",
    }
    for expr in (
        exprs["BaselithcoreLlmErrorRatio"],
        exprs["BaselithcoreLlmServedByFallback"],
    ):
        # Embedding calls share the histogram; they are not LLM calls.
        assert 'gen_ai_operation_name!="embeddings"' in expr
        # A floor of 1 call/s would shrink the ratio on a quiet deployment.
        assert "clamp_min" in expr and ", 1)" not in expr


class TestTheGateItself:
    """The extractor and the registry scan, so a green gate means something."""

    def test_names_ignore_functions_labels_ranges_and_grouping(self) -> None:
        expr = (
            'max by (component) (rate(foo_total{a="b",c=~"x|y"}[5m])) '
            "/ on () group_left () clamp_min(bar_seconds_count, 1e-9) "
            "or vector(0) > 0.5 and time() - baz"
        )
        assert metric_names(expr) == {"foo_total", "bar_seconds_count", "baz"}

    def test_a_registered_but_never_emitted_metric_is_reported(self) -> None:
        # The audited case: registered in a deprecation table, never emitted.
        assert "mas_llm_requests_total" not in _registered()
        assert _dead_references({"Old": "rate(mas_llm_requests_total[5m])"})

    def test_the_series_the_shipped_alerts_need_resolve(self) -> None:
        registered = _registered()
        assert registered["mas_llm_errors_total"].binding == "LLM_ERRORS_TOTAL"
        assert (
            registered["gen_ai_client_operation_duration_seconds_count"].binding
            == "GEN_AI_OPERATION_DURATION"
        )
        assert registered["security_events_total"].binding == "SECURITY_EVENTS"
        assert is_emitted(registered["mas_llm_errors_total"], _sources())
        unused = Metric("x", "Gauge", Path("x.py"), "NO_SUCH_COLLECTOR")
        assert not is_emitted(unused, _sources())
