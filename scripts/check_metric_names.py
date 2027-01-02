"""Every metric an alert or a dashboard reads is one the code exports.

A query on a series nobody produces is not an error in PromQL: it is an empty
vector. The alert never fires, the panel stays blank, and both look exactly
like a healthy service. This gate compares the names in

- the rule files of ``deploy/prometheus/``,
- the chart's ``PrometheusRule`` template (read as text, so every alert is
  checked whatever the values switch off, and ``helm`` is not needed),
- the dashboards of ``grafana/dashboards/``

with the metrics registered under ``baselith/``. The list of metrics is read from
the source on each run, so there is nothing to keep up to date here:

- ``Counter``/``Gauge``/``Histogram``/``Summary``/``Info``/``Enum`` and the
  ``*MetricFamily`` classes of ``prometheus_client``, imported under any name that
  still contains the class name, with the suffixes each one is exposed under
  (``_total``, ``_bucket``, ``_count``, ``_sum``, ``_info``);
- OpenTelemetry instruments (``meter.create_*``), under the name the
  OpenTelemetry-to-Prometheus translation gives them.

A metric that is registered but never given a value is refused too: it exports
nothing, or a constant 0. Series made by something else (kube-state-metrics, the
kubelet, the client library's process collector, Prometheus itself) are
recognised by prefix, recording rules by their ``record:`` line.

Usage:
    python scripts/check_metric_names.py          # gate
    python scripts/check_metric_names.py --list   # every series the code exports
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SOURCE = "baselith"
RULES = "deploy/prometheus/*.yml"
CHART_RULES = "deploy/helm/baselithcore/templates/prometheusrule.yaml"
DASHBOARDS = "grafana/dashboards/**/*.json"

#: Series produced outside this code base, by who produces them. ``process_`` and
#: ``python_`` come from prometheus_client's default collectors, which only a
#: single-process deployment exports. The rest are the usual exporters beside an
#: application: node-exporter, cAdvisor, those of PostgreSQL and Redis, and the span
#: metrics of Tempo. No metric of this code starts like one of them (a test says so).
EXTERNAL_PREFIXES = (
    "container_",
    "kube_",
    "kubelet_",
    "node_",
    "pg_",
    "process_",
    "python_",
    "redis_",
    "scrape_",
    "traces_spanmetrics_",
)
#: Series Prometheus writes itself, besides ``scrape_*``.
PROMETHEUS_SERIES = frozenset({"up", "ALERTS", "ALERTS_FOR_STATE"})

_SUFFIXES: dict[str, tuple[str, ...]] = {
    "Counter": ("_total",),
    "Histogram": ("_bucket", "_count", "_sum"),
    "Summary": ("", "_count", "_sum"),
    "Info": ("_info",),
    "Gauge": ("",),
    "Enum": ("",),
}
_OTEL_KINDS = {
    "create_counter": "Counter",
    "create_observable_counter": "Counter",
    "create_histogram": "Histogram",
    "create_gauge": "Gauge",
    "create_observable_gauge": "Gauge",
    "create_up_down_counter": "Gauge",
    "create_observable_up_down_counter": "Gauge",
}
#: UCUM units as the OpenTelemetry-to-Prometheus translation spells them.
_OTEL_UNITS = {"s": "seconds", "ms": "milliseconds", "us": "microseconds"} | {
    "By": "bytes",
    "KiBy": "kibibytes",
    "MiBy": "mebibytes",
}
#: How a value is recorded on a collector.
_RECORDS = (
    "labels|inc|dec|set|observe|info|state|time|set_function|set_to_current_time"
    "|track_inprogress|count_exceptions|add|record"
)

_PROMQL_WORDS = frozenset(
    "and or unless bool offset by without on ignoring group_left group_right "
    "inf nan start end".split()
)
_STRING = re.compile(r'"(?:[^"\\]|\\.)*"' r"|'(?:[^'\\]|\\.)*'")
_MODIFIER = re.compile(
    r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)"
)
_IDENT = re.compile(r"(?<![A-Za-z0-9_.:$])[A-Za-z_:][A-Za-z0-9_:]*")
_RULE_KEY = re.compile(
    r"^(?P<lead>\s*(?:- )?)(?P<key>alert|record|expr):(?P<value>.*)$"
)
_TEMPLATE = re.compile(r"\{\{.*?\}\}")
_LABEL_VALUES = re.compile(r"label_values\(\s*(.+)\s*,\s*\w+\s*\)", re.DOTALL)


@dataclass(frozen=True)
class Metric:
    """One collector found in the source."""

    name: str
    kind: str
    path: Path
    #: The variable or attribute it is bound to; ``None`` when a custom collector
    #: yields it or a container holds it, so that its use cannot be followed.
    binding: str | None

    def series(self) -> set[str]:
        """The series names a scrape of this collector shows."""
        name = self.name.removesuffix("_total") if self.kind == "Counter" else self.name
        return {name + suffix for suffix in _SUFFIXES[self.kind]}


def metric_names(expr: str) -> set[str]:
    """The metric names a PromQL expression selects."""
    expr = _STRING.sub('""', expr)
    expr = re.sub(r"#.*", " ", expr)
    expr = re.sub(r"\{[^}]*\}", " ", expr)  # label matchers
    expr = re.sub(r"\[[^\]]*\]", " ", expr)  # range selectors
    expr = _MODIFIER.sub(" ", expr)  # grouping label lists
    return {
        match.group(0)
        for match in _IDENT.finditer(expr)
        if match.group(0).lower() not in _PROMQL_WORDS
        and not expr[match.end() :].lstrip().startswith("(")  # a function call
    }


def _constants(tree: ast.Module) -> dict[str, str]:
    """Module-level names bound to a string, for ``Counter(NAME, ...)``."""
    found: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign | ast.AnnAssign) and isinstance(
            node.value, ast.Constant
        ):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and isinstance(node.value.value, str):
                    found[target.id] = node.value.value
    return found


def _text(node: ast.expr | None, constants: dict[str, str]) -> str | None:
    """The string an argument stands for, when the source says it."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return constants.get(node.id) if isinstance(node, ast.Name) else None


def _otel_name(name: str, kind: str, unit: str) -> str:
    """The Prometheus base name of an OpenTelemetry instrument."""
    base = re.sub(r"[^A-Za-z0-9_:]+", "_", name)
    word = "ratio" if unit == "1" and kind == "Gauge" else _OTEL_UNITS.get(unit, "")
    stem = base.removesuffix("_total") if kind == "Counter" else base
    return f"{stem}_{word}" if word and not stem.endswith(f"_{word}") else stem


def _read_call(call: ast.Call, constants: dict[str, str]) -> tuple[str, str] | None:
    """``(name, kind)`` of the collector a call builds, or ``None``."""
    func = call.func
    callee = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
    keywords = {k.arg: k.value for k in call.keywords if k.arg}
    args = call.args
    name = _text(args[0] if args else keywords.get("name"), constants)
    if name is None:
        return None
    second = args[1] if len(args) > 1 else None
    if callee in _OTEL_KINDS:
        unit = _text(second or keywords.get("unit"), constants) or ""
        return _otel_name(name, _OTEL_KINDS[callee], unit), _OTEL_KINDS[callee]
    kind = next((k for k in _SUFFIXES if k in callee), None)
    # The help text is what tells it from ``collections.Counter("abc")``.
    if (
        kind is None
        or _text(second or keywords.get("documentation"), constants) is None
    ):
        return None
    parts = [_text(keywords.get(k), constants) for k in ("namespace", "subsystem")]
    full = "_".join([*(part for part in parts if part), name])
    unit = _text(keywords.get("unit"), constants) or ""
    return (f"{full}_{unit}" if unit and not full.endswith(f"_{unit}") else full), kind


def _bindings(tree: ast.Module) -> dict[ast.Call, str]:
    """The name each call's value is assigned to, through wrappers and conditions."""
    bound: dict[ast.Call, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign | ast.AnnAssign) or node.value is None:
            continue
        target = node.targets[0] if isinstance(node, ast.Assign) else node.target
        name = (
            target.id if isinstance(target, ast.Name) else getattr(target, "attr", "")
        )
        pending: list[ast.AST] = [node.value] if name else []
        while pending:
            current = pending.pop()
            if isinstance(current, ast.Dict | ast.List | ast.Tuple | ast.Set):
                continue  # held by a container: used under another name
            if isinstance(current, ast.Call):
                bound[current] = name
            pending.extend(ast.iter_child_nodes(current))
    return bound


def read_sources(root: Path = ROOT) -> dict[Path, str]:
    """The text of every Python module that may register or feed a metric."""
    return {
        path: path.read_text(encoding="utf-8")
        for path in sorted((root / SOURCE).rglob("*.py"))
        if "__pycache__" not in path.parts
    }


def registered_metrics(sources: dict[Path, str]) -> dict[str, Metric]:
    """Every series the code can export, with the collector behind it."""
    found: dict[str, Metric] = {}
    for path, text in sources.items():
        if not any(kind in text for kind in (*_SUFFIXES, *_OTEL_KINDS)):
            continue
        tree = ast.parse(text)
        constants = _constants(tree)
        bindings = _bindings(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            read = _read_call(node, constants)
            if read is None:
                continue
            func = node.func
            callee = (
                func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            )
            family = callee.endswith("MetricFamily")
            metric = Metric(*read, path, None if family else bindings.get(node))
            found.update(dict.fromkeys(metric.series(), metric))
    return found


def is_emitted(metric: Metric, sources: dict[Path, str]) -> bool:
    """Whether any module records a value through the collector's name."""
    if metric.binding is None:
        return True
    call = re.compile(rf"\b{re.escape(metric.binding)}\s*\.\s*(?:{_RECORDS})\s*\(")
    return any(call.search(text) for text in sources.values())


def rule_exprs(text: str) -> Iterator[tuple[str, str, str]]:
    """``(rule name, key, value)`` of each rule in a rule file or chart template.

    Read line by line rather than parsed: a Helm template is not YAML until it is
    rendered, and both files write a rule the same way.
    """
    name = ""
    lines = text.splitlines()
    for number, line in enumerate(lines):
        match = _RULE_KEY.match(line)
        if match is None:
            continue
        value = [re.sub(r"^\s*[|>][-+]?\s*$", "", match["value"])]
        for following in lines[number + 1 :]:
            indent = len(following) - len(following.lstrip())
            if following.strip() and indent <= len(match["lead"]):
                break
            value.append(following)
        joined = _TEMPLATE.sub("1", "\n".join(value)).strip()
        if joined[:1] in {"'", '"'} and joined[-1:] == joined[:1]:
            joined = joined[1:-1]
        if match["key"] == "expr":
            yield name, "expr", joined
        else:
            name = joined
            yield name, match["key"], joined


def dashboard_exprs(data: Any, title: str = "") -> Iterator[tuple[str, str]]:
    """``(panel title, query)`` of each PromQL query in a dashboard, rows included."""
    if isinstance(data, list):
        for item in data:
            yield from dashboard_exprs(item, title)
    if not isinstance(data, dict):
        return
    source = data.get("datasource")
    if isinstance(source, dict) and source.get("type", "prometheus") != "prometheus":
        return
    title = str(data.get("title") or data.get("name") or title)
    for key, value in data.items():
        if key == "expr" and isinstance(value, str):
            yield title, value
        elif key in {"query", "definition"} and isinstance(value, str):
            variable = _LABEL_VALUES.search(value)
            if variable:
                yield title, variable.group(1)
        else:
            yield from dashboard_exprs(value, title)


def _reads_another_source(data: Any) -> bool:
    """Whether a dashboard has queries, for something that is not Prometheus."""
    if isinstance(data, list):
        return any(_reads_another_source(item) for item in data)
    if not isinstance(data, dict):
        return False
    source = data.get("datasource")
    kind = source.get("type", "prometheus") if isinstance(source, dict) else ""
    if "expr" in data and kind not in {"", "prometheus"}:
        return True
    return any(_reads_another_source(value) for value in data.values())


def _queries(root: Path) -> tuple[list[tuple[str, str, str]], set[str], list[str]]:
    """``(file, where, query)`` of everything to check, recorded names, problems."""
    queries: list[tuple[str, str, str]] = []
    recorded: set[str] = set()
    problems: list[str] = []
    rule_files = [*sorted(root.glob(RULES)), root / CHART_RULES]
    dashboards = sorted(root.glob(DASHBOARDS))
    if not dashboards:
        problems.append(f"{DASHBOARDS}: no dashboard found, so none was checked")
    for path in [*rule_files, *dashboards]:
        label = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        before = len(queries)
        if path.suffix == ".json":
            board = json.loads(text)
            queries += [(label, *found) for found in dashboard_exprs(board)]
            if len(queries) == before and _reads_another_source(board):
                continue
        else:
            for name, key, value in rule_exprs(text):
                if key == "expr":
                    queries.append((label, name, value))
                elif key == "record":
                    recorded.add(value)
        if len(queries) == before:
            problems.append(f"{label}: no query found, so nothing was checked")
    return queries, recorded, problems


def check(root: Path = ROOT) -> list[str]:
    """One line for each name that a query reads and nothing exports."""
    sources = read_sources(root)
    registered = registered_metrics(sources)
    queries, recorded, problems = _queries(root)
    emitted: dict[str, bool] = {}
    for label, where, query in queries:
        for name in sorted(metric_names(query)):
            if (
                name in recorded
                or name in PROMETHEUS_SERIES
                or name.startswith(EXTERNAL_PREFIXES)
            ):
                continue
            metric = registered.get(name)
            if metric is None:
                problems.append(f"{label}: {where}: {name} is registered nowhere")
                continue
            if name not in emitted:
                emitted[name] = is_emitted(metric, sources)
            if not emitted[name]:
                problems.append(
                    f"{label}: {where}: {name} ({metric.binding}) is registered "
                    "but never given a value"
                )
    return problems


def main(argv: list[str] | None = None) -> int:
    """Run the gate; return the process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--list", action="store_true", help="print the known series")
    if parser.parse_args(argv).list:
        for name, metric in sorted(registered_metrics(read_sources()).items()):
            print(f"{name}  {metric.path.relative_to(ROOT).as_posix()}")
        return 0
    problems = check()
    if problems:
        print("Queries that read a metric the code does not export:\n")
        print("\n".join(f"  {problem}" for problem in problems))
        print(
            "\nUse a name from `python scripts/check_metric_names.py --list`, or "
            "drop the query: on a missing series an alert never fires and a panel "
            "stays empty."
        )
        return 1
    print("Every metric named in the alert rules and the dashboards exists.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
