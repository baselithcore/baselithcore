"""Every metric an alert rule reads is one the code registers AND emits.

An alert on a series nothing produces never fires, and nothing says so: in
PromQL an absent series is an empty vector, which compares as "not firing".
Two shipped Helm alerts (LLM error ratio, LLM served by fallback) divided by
``mas_llm_requests_total`` — registered, incremented nowhere — for exactly
that reason. ``promtool`` is not part of the toolchain and could not catch it
anyway, so this is a static gate over the rendered chart and the compose rule
files: each metric name in an ``expr`` must map to a collector registered
under ``baselith/`` whose constant is ``.inc``/``.observe``/``.set``/``.labels``
called somewhere. Series from kube-state-metrics, the kubelet and the client
library's process collector are the only exemption.
"""

from __future__ import annotations

import ast
import re
from functools import cache
from pathlib import Path

import pytest
import yaml

from tests.unit.helm import REPO_ROOT, documents, render

BASELITH = REPO_ROOT / "baselith"
COMPOSE_RULE_FILES = sorted((REPO_ROOT / "deploy" / "prometheus").glob("*.yml"))

#: Series produced outside this codebase: kube-state-metrics, the kubelet, and
#: prometheus_client's default process collector. The last one is only on the
#: default registry: a multi-worker deployment (PROMETHEUS_MULTIPROC_DIR) serves
#: the multiprocess registry, which has no ``process_*`` series, so the compose
#: CPU/memory alerts are silent there — a known gap, not one this gate judges.
EXTERNAL_PREFIXES = ("kube_", "kubelet_", "process_")
#: Series Prometheus synthesises itself for every scrape target.
PROMETHEUS_SERIES = {"up", "scrape_duration_seconds", "scrape_samples_scraped"}
_COLLECTOR_KINDS = {"Counter", "Gauge", "Histogram", "Summary"}
_PROMQL_WORDS = {
    "and",
    "or",
    "unless",
    "bool",
    "offset",
    "by",
    "without",
    "on",
    "ignoring",
    "group_left",
    "group_right",
    "inf",
    "nan",
}
_MODIFIER = re.compile(
    r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)"
)
_IDENT = re.compile(r"(?<![A-Za-z0-9_.:])[A-Za-z_:][A-Za-z0-9_:]*")


def metric_names(expr: str) -> set[str]:
    """The metric names a PromQL expression selects."""
    expr = re.sub(r'"(?:[^"\\]|\\.)*"', '""', expr)
    expr = re.sub(r"\{[^}]*\}", " ", expr)  # label matchers
    expr = re.sub(r"\[[^\]]*\]", " ", expr)  # range selectors
    expr = _MODIFIER.sub(" ", expr)  # grouping label lists
    names: set[str] = set()
    for match in _IDENT.finditer(expr):
        token = match.group(0)
        if expr[match.end() :].lstrip().startswith("("):
            continue  # a function call
        if token.lower() not in _PROMQL_WORDS:
            names.add(token)
    return names


def _collector_call(node: ast.AST) -> tuple[str, str] | None:
    """(kind, metric name) of the collector a module-level value builds."""
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call) or not sub.args:
            continue
        func = sub.func
        kind = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        first = sub.args[0]
        if (
            kind in _COLLECTOR_KINDS
            and isinstance(first, ast.Constant)
            and isinstance(first.value, str)
        ):
            return kind, first.value
    return None


def _exposed(kind: str, name: str) -> set[str]:
    """The series names prometheus_client exposes for one collector."""
    if kind == "Counter":
        return {name.removesuffix("_total") + "_total"}
    if kind in {"Histogram", "Summary"}:
        suffixes = ("_count", "_sum") + (("_bucket",) if kind == "Histogram" else ())
        return {name + suffix for suffix in suffixes}
    return {name}


@cache
def _sources() -> dict[Path, str]:
    return {
        path: path.read_text(encoding="utf-8")
        for path in BASELITH.rglob("*.py")
        if "__pycache__" not in path.parts
    }


def _module_level(body: list[ast.stmt]) -> list[ast.stmt]:
    """Statements that run at import, including those inside ``try``/``if``.

    A collector guarded by ``try: from prometheus_client import Counter`` is
    still a module-level singleton; function and class bodies are not.
    """
    out: list[ast.stmt] = []
    for node in body:
        out.append(node)
        if isinstance(node, ast.Try):
            for block in (node.body, node.orelse, node.finalbody):
                out.extend(_module_level(block))
            for handler in node.handlers:
                out.extend(_module_level(handler.body))
        elif isinstance(node, ast.If):
            out.extend(_module_level(node.body))
            out.extend(_module_level(node.orelse))
    return out


@cache
def registered_series() -> dict[str, str]:
    """Exposed series name -> the constant its collector is bound to."""
    series: dict[str, str] = {}
    for source in _sources().values():
        if not any(kind + "(" in source for kind in _COLLECTOR_KINDS):
            continue
        for node in _module_level(ast.parse(source).body):
            if not isinstance(node, ast.Assign | ast.AnnAssign) or node.value is None:
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            found = _collector_call(node.value)
            if found and names:
                for exposed in _exposed(*found):
                    series[exposed] = names[0]
    return series


def is_emitted(constant: str) -> bool:
    """Whether any module records a value through ``constant``."""
    call = re.compile(
        rf"\b{re.escape(constant)}\s*\.\s*(?:labels|inc|dec|set|observe)\s*\("
    )
    return any(call.search(source) for source in _sources().values())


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
    registered = registered_series()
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
            constant = registered.get(name)
            if constant is None:
                problems.append(f"{rule}: {name} is registered nowhere under baselith/")
            elif not is_emitted(constant):
                problems.append(f"{rule}: {name} ({constant}) is never emitted")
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
        assert "mas_llm_requests_total" not in registered_series()
        assert _dead_references({"Old": "rate(mas_llm_requests_total[5m])"})

    def test_the_series_the_shipped_alerts_need_resolve(self) -> None:
        registered = registered_series()
        assert registered["mas_llm_errors_total"] == "LLM_ERRORS_TOTAL"
        assert (
            registered["gen_ai_client_operation_duration_seconds_count"]
            == "GEN_AI_OPERATION_DURATION"
        )
        assert registered["security_events_total"] == "SECURITY_EVENTS"
        assert is_emitted("LLM_ERRORS_TOTAL")
        assert not is_emitted("NO_SUCH_COLLECTOR")
