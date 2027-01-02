"""The metric-name gate: what it reads, what it accepts, what it refuses."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from scripts import check_metric_names as gate

pytestmark = pytest.mark.unit

CODE = """
import collections
from prometheus_client import Counter, Gauge, Histogram, Summary
from prometheus_client import Counter as PrometheusCounter
from prometheus_client.metrics_core import GaugeMetricFamily

NAME = "named_total"
JOBS = Counter("jobs_total", "Jobs.", ["state"])
BARE = Counter("bare", "Exposed with _total all the same.")
NAMED = Counter(NAME, "Name held by a constant.")
WAIT = Wrapper(Histogram("wait_seconds", "Wait.", buckets=(1, 2)))
SIZE = Summary("size_bytes", "Size.")
PREFIXED = Gauge("depth", "Depth.", namespace="app", unit="items")
UNUSED = Gauge("unused_gauge", "Never set.")
WORDS = collections.Counter("not_a_metric")

JOBS.labels(state="ok").inc()
BARE.inc(); NAMED.inc(); WAIT.observe(1); SIZE.observe(1); PREFIXED.set(1)


class Collector:
    def __init__(self):
        self._events = PrometheusCounter("events_total", "Events.") if True else None

    def add(self):
        self._events.inc()

    def collect(self):
        yield GaugeMetricFamily("live_state", "Read at scrape time.")


def otel(meter):
    calls = meter.create_counter("rpc.client.calls")
    calls.add(1)
    duration = meter.create_histogram("rpc.client.duration", unit="ms")
    duration.record(1)
"""
RULES = """
groups:
  - name: g
    rules:
      - record: slo:jobs:rate5m
        expr: |
          sum(rate(jobs_total{{state="failed"}}[5m]))  # a comment
          / clamp_min(sum(rate(jobs_total[5m])), 1e-9)
      - alert: A
        expr: {expr}
        for: 5m
"""
CHART = """
        {{{{- if not (has "B" $off) }}}}
        - alert: B
          expr: |-
            sum({name}{{namespace="{{{{ $ns }}}}"}}) > {{{{ $t.limit }}}}
          for: 5m
        {{{{- end }}}}
"""


def _repo(
    root: Path,
    *,
    alert: str = "slo:jobs:rate5m > 0.1",
    chart: str = "jobs_total",
    panel: str = "jobs_total",
) -> Path:
    files = {
        "baselith/metrics.py": CODE,
        "deploy/prometheus/rules.yml": RULES.format(expr=alert),
        gate.CHART_RULES: CHART.format(name=chart),
        "grafana/dashboards/d.json": json.dumps(
            {
                "panels": [
                    {
                        "title": "Row",
                        "panels": [{"title": "P", "targets": [{"expr": panel}]}],
                    }
                ]
            }
        ),
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_the_repository_passes() -> None:
    assert gate.check() == []


@pytest.mark.parametrize(
    "series",
    [
        "jobs_total",
        "bare_total",
        "named_total",
        "events_total",
        "wait_seconds_bucket",
        "wait_seconds_count",
        "wait_seconds_sum",
        "size_bytes",
        "size_bytes_count",
        "app_depth_items",
        "live_state",
        "rpc_client_calls_total",
        "rpc_client_duration_milliseconds_bucket",
        "up",
        "kube_pod_info",
        "process_cpu_seconds_total",
    ],
)
def test_a_series_something_exports_is_accepted(series: str, tmp_path: Path) -> None:
    assert gate.check(_repo(tmp_path, panel=f"sum({series})")) == []


@pytest.mark.parametrize(
    "series",
    [
        "circuit_breaker_state",
        "not_a_metric_total",
        # Right collector, wrong suffix: each of these selects nothing.
        "wait_seconds",
        "jobs",
        "jobs_total_bucket",
        "rpc_client_duration_bucket",
    ],
)
@pytest.mark.parametrize("place", ["alert", "chart", "panel"])
def test_an_unknown_series_fails_wherever_it_is_read(
    place: str, series: str, tmp_path: Path
) -> None:
    (problem,) = gate.check(_repo(tmp_path, **{place: series}))
    assert f"{series} is registered nowhere" in problem


def test_a_series_nobody_gives_a_value_to_fails(tmp_path: Path) -> None:
    (problem,) = gate.check(_repo(tmp_path, panel="max(unused_gauge)"))
    assert "unused_gauge (UNUSED) is registered but never given a value" in problem


def test_a_file_the_gate_cannot_read_does_not_pass_as_checked(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / gate.CHART_RULES).write_text("kind: PrometheusRule\n", encoding="utf-8")
    (problem,) = gate.check(root)
    assert "no query found" in problem


def test_a_dashboard_in_a_folder_is_read_and_none_at_all_is_a_problem(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path, panel="sum(nobody_exports_this)")
    dashboard = root / "grafana/dashboards/d.json"
    (root / "grafana/dashboards/core").mkdir()
    dashboard = dashboard.rename(root / "grafana/dashboards/core/d.json")
    (unknown,) = gate.check(root)
    assert "nobody_exports_this" in unknown

    dashboard.unlink()
    (none_found,) = gate.check(root)
    assert "no dashboard found" in none_found


def test_a_dashboard_of_logs_alone_has_nothing_to_check(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    loki = {"type": "loki", "uid": "loki"}
    logs = {
        "panels": [{"targets": [{"expr": 'rate({job="x"}[1m])', "datasource": loki}]}]
    }
    board = root / "grafana/dashboards/logs.json"
    board.write_text(json.dumps(logs), encoding="utf-8")
    assert gate.check(root) == []

    board.write_text('{"panels": []}', encoding="utf-8")
    (problem,) = gate.check(root)
    assert "no query found" in problem


def test_no_metric_of_ours_hides_behind_an_exporters_prefix() -> None:
    ours = gate.registered_metrics(gate.read_sources(gate.ROOT))
    assert [name for name in ours if name.startswith(gate.EXTERNAL_PREFIXES)] == []


def test_names_leave_out_everything_that_is_not_a_selector() -> None:
    expr = (
        'max by (component) (rate(foo_total{a="b",c=~"x|y"}[$__rate_interval])) '
        "/ on () group_left () clamp_min(bar_seconds_count, 1e-9) "
        "or vector(0) > $limit and time() - baz offset 5m  # not_this"
    )
    assert gate.metric_names(expr) == {"foo_total", "bar_seconds_count", "baz"}


def test_a_dashboard_variable_is_a_query_too() -> None:
    board = {
        "templating": {"list": [{"name": "v", "query": "label_values(a_total, job)"}]},
        "panels": [
            {"title": "logs", "datasource": {"type": "loki"}, "expr": "x"},
            {"title": "p", "targets": [{"expr": "b_total"}]},
        ],
    }
    assert list(gate.dashboard_exprs(board)) == [("v", "a_total"), ("p", "b_total")]


@pytest.mark.parametrize(
    "path", sorted(gate.ROOT.glob(gate.RULES)), ids=lambda p: p.name
)
def test_the_line_reader_sees_every_rule_a_yaml_parser_sees(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    parsed = [
        (rule.get("alert") or rule["record"], gate.metric_names(rule["expr"]))
        for group in yaml.safe_load(text)["groups"]
        for rule in group["rules"]
    ]
    read = [
        (name, gate.metric_names(value))
        for name, key, value in gate.rule_exprs(text)
        if key == "expr"
    ]
    assert read == parsed


def test_the_command_reports_and_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert gate.main([]) == 0
    assert gate.main(["--list"]) == 0
    assert "http_requests_total" in capsys.readouterr().out
    monkeypatch.setattr(gate, "check", lambda: ["d.json: P: x is registered nowhere"])
    assert gate.main([]) == 1
    assert "x is registered nowhere" in capsys.readouterr().out
