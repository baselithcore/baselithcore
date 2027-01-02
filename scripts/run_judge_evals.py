#!/usr/bin/env python3
"""Scheduled LLM-as-judge eval run (NOT a merge gate).

Extends the deterministic regression replay with judge scoring via
``run_regression_async``: each case that passes the deterministic checks is
additionally scored by an LLM judge, and a low score fails the case. A judge
*error* does not fail the case, but a run in which the judge was mostly silent
says nothing about quality, so it is not a pass either (``--min-judged``).

Judging needs provider credentials and is nondeterministic, which is exactly
why this runs on a schedule (``nightly-evals`` workflow) instead of gating
merges.

Every run ends in one status, printed last and written to ``--report`` together
with what was judged, by which model and over which corpus:

=================== ==== ======================================================
Status              Exit Meaning
=================== ==== ======================================================
``PASSED``          0    Enough cases were judged and the pass rate holds.
``FAILED``          1    The pass rate is too low, a scenario no longer replays,
                         or the judge answered for too few cases.
``FAILED``          2    The eval assets do not load (always a repository bug).
``NOT_CONFIGURED``  3    No provider, credential or model: nothing was judged.
``SKIPPED``         0    ``--dry-run``: the assets load, nothing was judged.
=================== ==== ======================================================

Usage:
    python scripts/run_judge_evals.py \
        [--cases evals/cases] [--runs evals/runs/recorded_runs.json] \
        [--scenarios evals/scenarios] [--threshold 1.0] \
        [--judge-min-score 0.6] [--min-judged 0.8] [--report report.json] \
        [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from baselith.core.evaluation.regression_runner import (  # noqa: E402
    RecordedRun,
    RegressionLoadError,
    load_cases,
    load_recorded_runs,
    run_regression_async,
)
from baselith.core.evaluation.replay import (  # noqa: E402
    ReplayError,
    load_scenarios,
    replay_scenario,
)
from scripts.check_eval_baseline import dataset_sha256  # noqa: E402

PASSED, FAILED = "PASSED", "FAILED"
NOT_CONFIGURED, SKIPPED = "NOT_CONFIGURED", "SKIPPED"


def _unconfigured() -> str | None:
    """What is missing to reach a judge model, ``None`` when nothing is."""
    try:
        from baselith.core.config.services import get_llm_config
        from baselith.core.services.llm.runtime import provider_configured

        config = get_llm_config()
        if not provider_configured(config, config.provider):
            return f"no credentials for the LLM provider {config.provider!r}"
        default_model = type(config).model_fields["model"].default
        if config.provider != "ollama" and config.model == default_model:
            return f"LLM_MODEL is not set for the LLM provider {config.provider!r}"
    except Exception as exc:
        return f"the LLM configuration does not load ({type(exc).__name__})"
    return None


def _judge_details(judge: Any) -> dict[str, Any]:
    """Who judged, and with which settings."""
    from baselith.core.config.evaluation import get_evaluation_config
    from baselith.core.config.services import get_llm_config

    llm, evaluation = get_llm_config(), get_evaluation_config()
    prompt = judge.get_prompt("{query}", "{response}")
    return {
        "evaluator": type(judge).__name__,
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "provider": llm.provider,
        "model": llm.model,
        "samples": evaluation.judge_samples,
        "max_parallel": evaluation.judge_max_parallel,
    }


async def _replayed(directory: str) -> dict[str, RecordedRun]:
    """Run every scenario through the real agent loop; no provider is called."""
    runs = [await replay_scenario(scenario) for scenario in load_scenarios(directory)]
    return {run.case_id: run for run in runs}


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    evals = REPO_ROOT / "evals"
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--cases", default=str(evals / "cases"))
    parser.add_argument("--runs", default=str(evals / "runs" / "recorded_runs.json"))
    parser.add_argument("--scenarios", default=str(evals / "scenarios"))
    parser.add_argument("--threshold", type=float, default=1.0)
    parser.add_argument("--judge-min-score", type=float, default=0.6)
    parser.add_argument(
        "--min-judged",
        type=float,
        default=0.8,
        help="Share of the cases sent to the judge that must come back scored.",
    )
    parser.add_argument("--report", default=None)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Load assets and exit without judging (CI smoke).",
    )
    return parser.parse_args(argv)


def _run(args: argparse.Namespace, payload: dict[str, Any]) -> tuple[str, int, str]:
    """Do the run; returns ``(status, exit code, reason)`` and fills ``payload``."""
    try:
        cases = list(load_cases(Path(args.cases)))
        recorded = load_recorded_runs(Path(args.runs))
        recorded |= asyncio.run(_replayed(args.scenarios))
    except RegressionLoadError as exc:
        return FAILED, 2, f"eval assets failed to load: {exc}"
    except ReplayError as exc:
        return FAILED, 1, f"a scenario no longer replays: {exc}"
    payload["dataset_sha256"] = dataset_sha256(Path(args.cases).parent)
    print(f"Loaded {len(cases)} cases, {len(recorded)} runs.")

    if args.dry_run:
        return SKIPPED, 0, "dry run: the assets load, nothing was judged"
    missing = _unconfigured()
    if missing:
        return NOT_CONFIGURED, 3, missing

    from baselith.core.evaluation.judges import RelevanceEvaluator

    judge = RelevanceEvaluator()
    payload["judge"] = _judge_details(judge)
    report = asyncio.run(
        run_regression_async(
            cases,
            recorded,
            threshold=args.threshold,
            judge=judge,
            judge_min_score=args.judge_min_score,
        )
    )
    judged, silent = len(report.judge_scores), len(report.judge_errors)
    payload |= json.loads(report.to_json())
    payload["judged"] = judged

    if not judged:
        return FAILED, 1, "the judge scored no case"
    if judged < args.min_judged * (judged + silent):
        return FAILED, 1, f"the judge scored {judged} of {judged + silent} cases"
    if not report.meets_threshold:
        reason = f"pass rate {report.pass_rate:.2%} below {args.threshold:.2%}"
        return FAILED, 1, reason
    return PASSED, 0, f"{judged} cases judged, pass rate {report.pass_rate:.2%}"


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    payload: dict[str, Any] = {
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "commit": os.environ.get("GITHUB_SHA"),
        "judge_min_score": args.judge_min_score,
        "min_judged": args.min_judged,
        "judged": 0,
    }
    status, code, reason = _run(args, payload)
    payload |= {"status": status, "reason": reason}

    text = json.dumps(payload, indent=2, default=str)
    if args.report:
        Path(args.report).write_text(text + "\n", encoding="utf-8")
    if "results" in payload:
        print(text)
    print(f"{status}: {reason}", file=sys.stderr if code else sys.stdout)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
