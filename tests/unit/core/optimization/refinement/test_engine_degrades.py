"""What the refiner spends at worst, and what it does when a part fails."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import pytest

from baselith.core.optimization.refinement import ContrastiveRefiner, Execution
from baselith.core.skill_evolution.store import InMemoryPatternStore

from .conftest import Script
from .scenario import (
    BASE,
    DOMAIN_EDIT,
    MERGE,
    PROCEDURE_EDIT,
    RECOMPUTE,
    REFLECTION,
    SURFACE,
    TASK,
    ScriptedAgent,
    choose,
    proposals,
)


async def test_the_worst_case_spends_exactly_the_documented_bounds(
    script: Script, audits: list[dict[str, Any]]
):
    k = 2
    asked = {"Proposal": 0, "Composition": 0}

    def proposal(_prompt: str) -> dict[str, Any]:
        asked["Proposal"] += 1
        n = asked["Proposal"]
        # Every first answer is rejected (no run moment); every second is a
        # different text, so no run can be reused.
        moment = "" if n % 2 else "base1 summed by hand"
        return {
            "edits": [
                {"component": "guardrails", "text": f"Rule {n}.", "moment": moment}
            ]
        }

    def composition(_prompt: str) -> dict[str, Any]:
        asked["Composition"] += 1
        n = asked["Composition"]
        return {
            "decisions": [
                {
                    "component": "guardrails",
                    "source": "merged",
                    "text": f"Merged rule {n}.",
                    "evidence": "" if n % 2 else "procedure1 reported 42",
                }
            ]
        }

    script.on("Proposal", proposal)
    script.on("Composition", composition)
    script.on("_Verdict", {"why": "", "choice": "A"})
    script.on("Reflection", {"edits": [], "lesson": None})

    report = await ContrastiveRefiner(
        SURFACE, ScriptedAgent(), llm_service=object()
    ).refine(TASK, BASE, k=k)

    assert all(stage.attempts == 2 and not stage.fell_back for stage in report.stages)
    assert report.executions == 4 * k
    assert report.llm_calls == 6 * k + 2 == len(script.calls)
    # Authored stages never spend a hidden repair request; the record may.
    by_model = dict(script.retries)
    assert by_model["Proposal"] == 0 and by_model["Composition"] == 0
    assert by_model["Reflection"] == 1


async def test_finals_only_with_a_failed_judge_adopts_nothing(
    script: Script, audits: list[dict[str, Any]]
):
    asked = {"n": 0}

    def composition(_prompt: str) -> dict[str, Any]:
        asked["n"] += 1
        return {
            "decisions": [
                {
                    "component": "guardrails",
                    "source": "merged",
                    "text": f"{RECOMPUTE} Variant {asked['n']}.",
                    "evidence": "procedure1 reported 42",
                }
            ]
        }

    script.on("Proposal", proposals(PROCEDURE_EDIT, DOMAIN_EDIT))
    script.on("Composition", composition)
    script.on("_Verdict", RuntimeError("judge unavailable"))
    script.on("Reflection", REFLECTION)
    store = InMemoryPatternStore()

    report = await ContrastiveRefiner(
        SURFACE,
        ScriptedAgent(),
        llm_service=object(),
        select_from="finals",
        pattern_store=store,
    ).refine(TASK, BASE, k=2)

    assert report.choice is not None and report.choice.decided_by == "fallback"
    assert not report.changed and report.adopted == BASE
    assert report.adopted_label == "base1"
    assert audits == []
    assert report.lesson is None and await store.list_patterns() == []


async def test_a_reflector_that_fails_leaves_the_decision_standing(
    script: Script, audits: list[dict[str, Any]]
):
    script.on("Proposal", proposals(PROCEDURE_EDIT, DOMAIN_EDIT))
    script.on("Composition", MERGE)
    script.on("_Verdict", choose("final1", ["base1", "final1"]))
    script.on("Reflection", RuntimeError("budget exceeded"))

    report = await ContrastiveRefiner(
        SURFACE, ScriptedAgent(), llm_service=object()
    ).refine(TASK, BASE)

    assert report.changed and report.adopted_label == "final1"
    assert report.edit_verdicts == () and report.lesson is None
    assert len(audits) == 1


async def test_a_lesson_the_store_refuses_stays_on_the_report(
    script: Script, audits: list[dict[str, Any]]
):
    class _Refusing(InMemoryPatternStore):
        async def upsert(self, pattern: Any) -> Any:
            raise ConnectionError("store down")

    script.on("Proposal", proposals(PROCEDURE_EDIT, DOMAIN_EDIT))
    script.on("Composition", MERGE)
    script.on("_Verdict", choose("final1", ["base1", "final1"]))
    script.on("Reflection", REFLECTION)

    report = await ContrastiveRefiner(
        SURFACE, ScriptedAgent(), llm_service=object(), pattern_store=_Refusing()
    ).refine(TASK, BASE)

    assert report.lesson is not None and report.pattern_id is None


async def test_an_executor_that_returns_the_wrong_thing_is_a_failed_run(
    script: Script, audits: list[dict[str, Any]]
):
    async def sloppy(bundle: Mapping[str, str], task: str) -> Any:
        return "total: 41"

    report = await ContrastiveRefiner(SURFACE, sloppy, llm_service=object()).refine(
        TASK, BASE
    )

    assert not report.changed
    assert not report.probes["base1"].delivered
    assert "AttributeError" in report.probes["base1"].error
    # Nothing was delivered, so the authors still ran and were told so.
    assert "DELIVERED NOTHING" in script.prompts("Proposal")[0]


async def test_runs_in_flight_never_exceed_the_concurrency_bound(script: Script):
    in_flight = 0
    peak = 0

    async def slow(bundle: Mapping[str, str], task: str) -> Execution:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return Execution(output="total: 41")

    script.on("Proposal", {"keep_base": True})

    report = await ContrastiveRefiner(
        SURFACE, slow, llm_service=object(), max_concurrency=2
    ).refine(TASK, BASE, k=6)

    assert report.executions == 6
    assert peak == 2


async def test_a_round_after_one_that_changed_nothing_still_edits_the_original(
    script: Script, audits: list[dict[str, Any]]
):
    script.on("Proposal", {"keep_base": True})

    report = await ContrastiveRefiner(
        SURFACE, ScriptedAgent(), llm_service=object()
    ).refine(TASK, BASE, k=2, mode="sequential")

    assert not report.changed and report.finals == ()
    round_two = next(p for p in script.prompts("Proposal") if "round 2 of 2" in p)
    assert "still editing the original configuration" in round_two
    assert "Runs of the original configuration" not in round_two


async def test_a_later_composer_reads_the_checkpoints_own_run(
    script: Script, audits: list[dict[str, Any]]
):
    def by_round(prompt: str) -> dict[str, Any]:
        if "This is round 2 of 2" in prompt:
            return {"keep_base": True}
        return proposals(PROCEDURE_EDIT, {"keep_base": True})(prompt)

    script.on("Proposal", by_round)
    script.on("Composition", {"decisions": [MERGE["decisions"][0]]})
    script.on("_Verdict", {"why": "", "choice": "A"})
    script.on("Reflection", {"edits": [], "lesson": None})

    await ContrastiveRefiner(SURFACE, ScriptedAgent(), llm_service=object()).refine(
        TASK, BASE, k=2, mode="sequential"
    )

    last = script.prompts("Composition")[1]
    own = last.index("Run `checkpoint1`: delivered a result.")
    original = last.index("## Runs of the original configuration `base`")
    assert own < original


def test_an_unknown_selection_pool_is_refused():
    with pytest.raises(ValueError, match="select_from"):
        ContrastiveRefiner(
            SURFACE,
            ScriptedAgent(),
            select_from="final",  # type: ignore[arg-type]
        )
