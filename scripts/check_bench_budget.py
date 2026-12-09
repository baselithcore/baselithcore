"""Ratchet over the deterministic cost of the code: counts, never seconds.

``benchmarks/baseline.json`` freezes what the code costs in units that do not
depend on the machine: modules imported by each entry point and by a ready app,
the heavy SDKs a deployment holds in memory, and per request - log records,
spans, Redis round trips and commands, DB calls, audit events, threads hopped,
model calls. This script measures them now (in fresh subprocesses, offline, in a
few seconds) and compares:

* a count **above** its baseline fails - something got more expensive;
* a count **below** it passes and says so, because the baseline can be
  tightened and a baseline that stays loose is a regression waiting to hide;
* a status code that is not what it was fails - a count measured on a request
  that no longer succeeds means nothing;
* a baselined metric the harness no longer produces fails; one it produces that
  is not baselined fails until it is added on purpose.

There is **no flag that absorbs growth**. ``--tighten`` only ever *lowers* a
value (and adds metrics that are not baselined yet); it refuses to write
anything while a count is above its baseline. Raising a budget is a hand edit of
``benchmarks/baseline.json`` that a reviewer reads - exactly like the other
ratchets (``file-size-cap``, ``exception-hygiene``).

Wall-clock numbers are not here on purpose: see ``benchmarks/http_bench.py``.

    python scripts/check_bench_budget.py             # the gate (pre-push hook)
    python scripts/check_bench_budget.py --report    # every metric vs baseline
    python scripts/check_bench_budget.py --tighten   # lock in what shrank
    python scripts/check_bench_budget.py --json      # print the measured metrics
    python scripts/check_bench_budget.py --tree DIR  # measure another checkout
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = REPO_ROOT / "benchmarks" / "baseline.json"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

Metric = int | str

#: Per-request counts gated for every HTTP case.
HTTP_COUNTS = (
    "log_records",
    "spans",
    "redis_round_trips",
    "redis_commands",
    "db_calls",
    "audit_events",
    "thread_hops",
    "modules_imported",
    "llm_calls",
)


def is_set_metric(name: str) -> bool:
    """Metrics holding a comma-separated set (a heavy-SDK list), not a number."""
    return name.endswith((".heavy", ".heavy_loaded", ".heavy_after_factory"))


def is_exact_metric(name: str) -> bool:
    """Metrics that must match exactly (a status code), not stay under a ceiling."""
    return name.endswith(".status")


# --------------------------------------------------------------------------
# Measurement -> flat metrics
# --------------------------------------------------------------------------


def _join(names: Sequence[str]) -> str:
    return ",".join(sorted(names))


def flatten_imports(result: Mapping[str, Mapping[str, Any]]) -> dict[str, Metric]:
    """``imports.<entry>.modules`` and ``imports.<entry>.heavy``."""
    metrics: dict[str, Metric] = {}
    for name, got in result.items():
        metrics[f"imports.{name}.modules"] = int(got["modules"])
        metrics[f"imports.{name}.heavy"] = _join(got["heavy"])
    return metrics


def flatten_startup(result: Mapping[str, Any]) -> dict[str, Metric]:
    """Module counts and the heavy-SDK set of a started app."""
    return {
        "startup.modules_after_factory": int(result["modules_after_factory"]),
        "startup.modules_after_create_app": int(result["modules_after_create_app"]),
        "startup.modules_at_ready": int(result["modules_at_ready"]),
        "startup.threads_at_ready": int(result["threads"]),
        "startup.heavy_after_factory": _join(result["heavy_after_factory"]),
        "startup.heavy_loaded": _join(result["heavy_loaded"]),
    }


def flatten_http(result: Mapping[str, Any]) -> tuple[dict[str, Metric], list[str]]:
    """``http.<case>.status`` and ``http.<case>.<count>``, plus warnings."""
    metrics: dict[str, Metric] = {}
    warnings: list[str] = []
    for case, got in result["cases"].items():
        metrics[f"http.{case}.status"] = int(got["status"])
        if "error" in got:
            warnings.append(f"{case}: answered {got['status']}: {got['error'][:160]}")
        counts = got.get("counts", {})
        for key in HTTP_COUNTS:
            if key in counts:
                metrics[f"http.{case}.{key}"] = int(counts[key])
        if got.get("stable") is False:
            warnings.append(
                f"{case}: counts varied between identical requests (kept the maximum)"
            )
    for script in result.get("unknown_redis_scripts", []):
        warnings.append(f"redis stand-in does not model the Lua script {script[:60]!r}")
    return metrics, warnings


def measure(tree: str | None = None) -> tuple[dict[str, Metric], list[str]]:
    """Run every probe (in parallel, each in its own interpreter) and flatten."""
    if tree:
        os.environ["BENCH_TREE"] = tree
    from benchmarks import http_bench, imports, startup

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_imports = pool.submit(imports.measure_imports)
        f_startup = pool.submit(startup.measure, "ollama")
        f_http = pool.submit(http_bench.measure, counts_only=True)
        metrics = flatten_imports(f_imports.result())
        metrics.update(flatten_startup(f_startup.result()))
        http_metrics, warnings = flatten_http(f_http.result())
    metrics.update(http_metrics)
    return metrics, warnings


# --------------------------------------------------------------------------
# Comparison
# --------------------------------------------------------------------------


@dataclass
class Verdict:
    """The outcome of comparing measured metrics with the baseline."""

    violations: list[str] = field(default_factory=list)
    improvements: list[str] = field(default_factory=list)
    unbaselined: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.violations and not self.unbaselined


def _as_set(value: Metric) -> set[str]:
    return {part for part in str(value).split(",") if part}


def compare(baseline: Mapping[str, Metric], measured: Mapping[str, Metric]) -> Verdict:
    """Compare ``measured`` against ``baseline``; never mutates either."""
    verdict = Verdict()
    for name, allowed in sorted(baseline.items()):
        if name not in measured:
            verdict.violations.append(
                f"{name}: baselined but no longer measured - the harness stopped "
                "producing it (a failing probe, or the case was removed)"
            )
            continue
        got = measured[name]
        if is_exact_metric(name):
            if got != allowed:
                verdict.violations.append(
                    f"{name}: {got}, expected {allowed} - a count measured on a "
                    "request that no longer succeeds as before means nothing"
                )
        elif is_set_metric(name):
            added = _as_set(got) - _as_set(allowed)
            removed = _as_set(allowed) - _as_set(got)
            if added:
                verdict.violations.append(
                    f"{name}: now also loads {sorted(added)} (baseline: {sorted(_as_set(allowed))})"
                )
            if removed:
                verdict.improvements.append(
                    f"{name}: no longer loads {sorted(removed)}"
                )
        else:
            if int(got) > int(allowed):
                verdict.violations.append(
                    f"{name}: {got}, over its baseline of {allowed}"
                )
            elif int(got) < int(allowed):
                verdict.improvements.append(
                    f"{name}: {got}, under its baseline of {allowed}"
                )
    verdict.unbaselined = sorted(set(measured) - set(baseline))
    return verdict


def tightened(
    baseline: Mapping[str, Metric], measured: Mapping[str, Metric]
) -> dict[str, Metric]:
    """The baseline with every value lowered to what was measured.

    Values never rise and nothing is removed; metrics the baseline does not have
    yet are added at their measured value. The caller has already refused to
    call this while :func:`compare` reports a violation.
    """
    out: dict[str, Metric] = dict(baseline)
    for name, got in measured.items():
        if name not in out:
            out[name] = got
        elif is_exact_metric(name):
            continue
        elif is_set_metric(name):
            out[name] = _join(sorted(_as_set(out[name]) & _as_set(got)))
        else:
            out[name] = min(int(out[name]), int(got))
    return out


# --------------------------------------------------------------------------
# Baseline file
# --------------------------------------------------------------------------


def load_baseline(path: Path = BASELINE_PATH) -> dict[str, Any]:
    """The baseline document (an empty one when the file does not exist)."""
    if not path.is_file():
        return {"metrics": {}}
    doc: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return doc


def write_baseline(doc: Mapping[str, Any], path: Path = BASELINE_PATH) -> None:
    """Write the baseline: stable key order, two-space indent, trailing newline."""
    text = json.dumps(
        {
            **{k: v for k, v in doc.items() if k != "metrics"},
            "metrics": dict(sorted(doc["metrics"].items())),
        },
        indent=2,
        ensure_ascii=False,
    )
    path.write_text(text + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _report(baseline: Mapping[str, Metric], measured: Mapping[str, Metric]) -> str:
    width = max((len(n) for n in measured), default=10)
    lines = [f"{'metric':<{width}}  {'baseline':>10}  {'measured':>10}"]
    for name in sorted(measured):
        base = baseline.get(name, "-")
        mark = ""
        if name in baseline and not is_exact_metric(name) and not is_set_metric(name):
            mark = (
                " <"
                if int(measured[name]) < int(base)
                else (" >" if int(measured[name]) > int(base) else "")
            )
        lines.append(f"{name:<{width}}  {base!s:>10}  {measured[name]!s:>10}{mark}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--report", action="store_true", help="print every metric against its baseline"
    )
    parser.add_argument(
        "--tighten",
        action="store_true",
        help="lower baselines to what shrank (never raises)",
    )
    parser.add_argument(
        "--json", action="store_true", help="print the measured metrics and exit"
    )
    parser.add_argument(
        "--from-json",
        metavar="FILE",
        help="use metrics from a --json run instead of measuring",
    )
    parser.add_argument(
        "--tree",
        metavar="DIR",
        help="measure this checkout's baselith instead of this one",
    )
    parser.add_argument(
        "--baseline", default=str(BASELINE_PATH), help=argparse.SUPPRESS
    )
    args = parser.parse_args(argv)

    if args.from_json:
        measured: dict[str, Metric] = json.loads(
            Path(args.from_json).read_text(encoding="utf-8")
        )
        warnings: list[str] = []
    else:
        try:
            measured, warnings = measure(args.tree)
        except RuntimeError as exc:
            print(f"bench-budget: could not measure: {exc}", file=sys.stderr)
            return 2
    if args.json:
        print(json.dumps(measured, indent=2, sort_keys=True))
        return 0

    path = Path(args.baseline)
    doc = load_baseline(path)
    baseline: dict[str, Metric] = doc.get("metrics", {})
    verdict = compare(baseline, measured)
    for warning in warnings:
        print(f"  note: {warning}", file=sys.stderr)
    if args.report:
        print(_report(baseline, measured))

    if verdict.violations:
        print(
            "Bench budget violations (a count grew; fix the cause, do not raise the budget):",
            file=sys.stderr,
        )
        for line in verdict.violations:
            print(f" - {line}", file=sys.stderr)
    if args.tighten:
        if verdict.violations:
            print(
                "Refusing to --tighten while a count is over its baseline; nothing written.",
                file=sys.stderr,
            )
            return 1
        new = tightened(baseline, measured)
        if new != baseline:
            doc["metrics"] = new
            write_baseline(doc, path)
            print(
                f"Tightened {sum(new.get(k) != baseline.get(k) for k in new)} metric(s) in {path.name}."
            )
        else:
            print("Nothing to tighten.")
        return 0
    if verdict.unbaselined:
        print(
            "Measured but not baselined (add them on purpose: --tighten adds, never raises):",
            file=sys.stderr,
        )
        for name in verdict.unbaselined:
            print(f" - {name} = {measured[name]}", file=sys.stderr)
    if not verdict.ok:
        return 1
    for line in verdict.improvements:
        print(f"  shrank: {line}")
    if verdict.improvements:
        print(
            f"{len(verdict.improvements)} metric(s) are under baseline: run --tighten to lock them in."
        )
    print(f"Bench budget OK ({len(baseline)} deterministic metrics within baseline).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
