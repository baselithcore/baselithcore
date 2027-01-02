"""The scheduled LLM-as-judge run says what it did, without invoking any LLM.

It is deliberately not part of the merge gate (nondeterministic, needs provider
credentials). What these tests pin is that a run which judged nothing can never
be read as a quality result.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from baselith.core.evaluation.base import JUDGE_UNAVAILABLE
from baselith.core.evaluation.judges import RelevanceEvaluator
from baselith.core.evaluation.protocols import EvaluationResult, QualityLevel
from scripts import run_judge_evals

REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPT = REPO_ROOT / "scripts" / "run_judge_evals.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "nightly-evals.yml"


def _run(report: Path, *args: str, **env_overrides: str):
    env = dict(os.environ)
    # Hermetic: no inherited or repo-.env credentials may turn this into a
    # live LLM run. Keys are set to EMPTY (not popped): the config layer
    # loads the project .env with override=False, so a present-but-empty
    # process variable shadows any real key in .env, and env_ignore_empty
    # then treats it as absent.
    for key in ("LLM_API_KEY", "LLM_OPENAI_API_KEY", "OPENAI_API_KEY", "LLM_MODEL"):
        env[key] = ""
    env["LLM_PROVIDER"] = "openai"  # keyed provider, key absent → unconfigured
    env.update(env_overrides)
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--report", str(report), *args],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env=env,
        timeout=120,
    )
    return result, json.loads(report.read_text(encoding="utf-8"))


def test_without_credentials_nothing_is_reported_as_passed(tmp_path):
    result, report = _run(tmp_path / "report.json")

    assert result.returncode == 3, result.stderr
    assert report["status"] == "NOT_CONFIGURED"
    assert report["judged"] == 0


def test_a_key_without_a_model_is_not_a_configuration(tmp_path):
    """The default model is a local one: a hosted provider would refuse it."""
    result, report = _run(tmp_path / "report.json", LLM_API_KEY="sk-not-a-key")

    assert result.returncode == 3, result.stderr
    assert "LLM_MODEL" in report["reason"]


def test_dry_run_loads_assets_and_says_it_skipped(tmp_path):
    result, report = _run(tmp_path / "report.json", "--dry-run")

    assert result.returncode == 0, result.stderr
    assert report["status"] == "SKIPPED"
    assert "30 cases, 30 runs" in result.stdout


class TestVerdict:
    @pytest.fixture
    def judge(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        """Run the script with a judge that answers ``scores(call number)``."""
        monkeypatch.setattr(run_judge_evals, "_unconfigured", lambda: None)

        def run(scores: Any, *args: str) -> tuple[int, dict[str, Any]]:
            calls = iter(range(10_000))

            async def evaluate(self: Any, *_: Any, **__: Any) -> EvaluationResult:
                score = scores(next(calls))
                return EvaluationResult(
                    score=score or 0.0,
                    quality=QualityLevel.GOOD,
                    feedback="",
                    metadata={JUDGE_UNAVAILABLE: score is None},
                )

            monkeypatch.setattr(RelevanceEvaluator, "evaluate", evaluate)
            path = tmp_path / "report.json"
            code = run_judge_evals.main(["--report", str(path), *args])
            return code, json.loads(path.read_text(encoding="utf-8"))

        return run

    def test_a_perfect_judge_passes_every_case(self, judge):
        code, report = judge(lambda _: 1.0)

        assert (code, report["status"]) == (0, "PASSED")
        assert report["judged"] == report["total"] == 30
        assert report["dataset_sha256"]
        assert report["judge"]["evaluator"] == "RelevanceEvaluator"
        assert {"provider", "model", "samples", "prompt_sha256"} <= set(report["judge"])

    def test_an_unreachable_judge_fails_the_run(self, judge):
        code, report = judge(lambda _: None, "--threshold", "0.8")

        assert (code, report["status"]) == (1, "FAILED")
        assert report["judged"] == 0

    def test_a_judge_that_answers_for_half_of_the_cases_fails_the_run(
        self, judge, monkeypatch
    ):
        monkeypatch.setenv("EVAL_JUDGE_SAMPLES", "1")
        monkeypatch.setattr(
            "baselith.core.evaluation.regression_runner._judge_defaults",
            lambda: (1, 1),
        )
        code, report = judge(lambda call: 1.0 if call % 2 else None)

        assert (code, report["status"]) == (1, "FAILED")
        assert report["judged"] == 15

    def test_low_scores_fail_the_run(self, judge):
        code, report = judge(lambda _: 0.1)

        assert (code, report["status"]) == (1, "FAILED")
        assert "pass rate" in report["reason"]

    def test_broken_assets_still_leave_a_report(self, judge, tmp_path):
        code, report = judge(lambda _: 1.0, "--cases", str(tmp_path / "missing"))

        assert (code, report["status"]) == (2, "FAILED")


def test_the_workflow_cannot_be_green_without_a_judge():
    """No model named: the job is skipped. Named but unusable: it fails."""
    job = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["judge_evals"]
    steps = {step["name"]: step for step in job["steps"] if "name" in step}

    assert job["if"] == "vars.JUDGE_EVALS_MODEL != ''"
    run = steps["Run judge evals"]
    assert run["env"]["LLM_MODEL"] == "${{ vars.JUDGE_EVALS_MODEL }}"
    assert "continue-on-error" not in run
    assert "|| true" not in run["run"]
    assert steps["Upload report"]["with"]["if-no-files-found"] == "error"
