"""The whole loop, from the first run to the stored lesson."""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.optimization.refinement import (
    ContrastiveRefiner,
)
from baselith.core.skill_evolution.store import InMemoryPatternStore

from .conftest import Script
from .scenario import (
    BALANCE,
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


async def test_one_step_adopts_the_composed_bundle_and_keeps_the_lesson(
    script: Script, audits: list[dict[str, Any]]
):
    script.on("Proposal", proposals(PROCEDURE_EDIT, DOMAIN_EDIT))
    script.on("Composition", MERGE)
    script.on("_Verdict", choose("final1", ["base1", "final1"]))
    script.on("Reflection", REFLECTION)
    store = InMemoryPatternStore()
    agent = ScriptedAgent()
    refiner = ContrastiveRefiner(
        SURFACE, agent, llm_service=object(), pattern_store=store
    )

    report = await refiner.refine(TASK, BASE, source="row 1: 40\nrow 2: 2")

    assert report.changed
    assert report.adopted == {**BASE, "guardrails": RECOMPUTE, "skills/ledger": BALANCE}
    assert report.adopted_label == "final1"
    assert report.output == "total: 42 (1 unbalanced row)"
    assert report.finals == ("final1",)
    assert [stage.label for stage in report.stages] == [
        "procedure1",
        "domain1",
        "final1",
    ]
    assert sorted(report.probes) == ["base1", "domain1", "final1", "procedure1"]
    # 4k runs and 3k authoring requests, plus the selector and the reflector.
    assert report.executions == 4
    assert report.llm_calls == 5
    assert report.cost_usd == pytest.approx(0.04)
    assert report.choice is not None and report.choice.decided_by == "judge"
    assert report.edit_verdicts[0].verdict.value == "helped"
    assert report.lesson is not None
    stored = await store.list_patterns()
    assert [pattern.id for pattern in stored] == [report.pattern_id]
    assert len(audits) == 1
    assert audits[0]["action"] == "refinement.propose"
    assert audits[0]["actor"] == "system:contrastive_refiner"
    assert audits[0]["details"]["changed"] == ["guardrails", "skills/ledger"]
    assert "Recompute" not in str(audits[0]["after"])  # digests, never the text


async def test_the_selector_never_sees_labels_and_the_reflector_gets_the_id_map(
    script: Script, audits: list[dict[str, Any]]
):
    script.on("Proposal", proposals(PROCEDURE_EDIT, DOMAIN_EDIT))
    script.on("Composition", MERGE)
    script.on("_Verdict", choose("final1", ["base1", "final1"]))
    script.on("Reflection", REFLECTION)

    await ContrastiveRefiner(SURFACE, ScriptedAgent(), llm_service=object()).refine(
        TASK, BASE
    )

    selector = script.prompts("_Verdict")[0]
    assert "final1" not in selector and "base1" not in selector
    reflector = script.prompts("Reflection")[0]
    assert "is run final1" in reflector and "is run base1" in reflector
    assert "recomputed total matches the rows" in reflector


async def test_when_the_unchanged_result_wins_nothing_changes(
    script: Script, audits: list[dict[str, Any]]
):
    script.on("Proposal", proposals(PROCEDURE_EDIT, {"keep_base": True}))
    script.on("Composition", {"decisions": [MERGE["decisions"][0]]})
    script.on("_Verdict", choose("base1", ["base1", "final1"]))
    script.on("Reflection", {"edits": [], "lesson": None})

    report = await ContrastiveRefiner(
        SURFACE, ScriptedAgent(), llm_service=object()
    ).refine(TASK, BASE)

    assert not report.changed
    assert report.adopted == BASE
    assert report.adopted_label == "base1"
    assert report.output == "total: 41"
    assert audits == []


async def test_a_bundle_that_already_ran_is_not_run_again(
    script: Script, audits: list[dict[str, Any]]
):
    # The composer adopts procedure1 whole: its run is reused for final1.
    script.on("Proposal", proposals(PROCEDURE_EDIT, {"keep_base": True}))
    script.on("Composition", {"decisions": [MERGE["decisions"][0]]})
    script.on("_Verdict", choose("final1", ["base1", "final1"]))
    script.on("Reflection", {"edits": [], "lesson": None})
    agent = ScriptedAgent()

    report = await ContrastiveRefiner(SURFACE, agent, llm_service=object()).refine(
        TASK, BASE
    )

    assert report.executions == 2  # base1 and procedure1; domain1 == base
    assert len(agent.bundles) == 2
    assert report.probes["final1"].output == report.probes["procedure1"].output
    assert report.probes["final1"].cost_usd == 0.0
    assert report.cost_usd == pytest.approx(0.02)
    assert "domain1" not in report.probes


async def test_no_supported_edit_means_no_composer_no_selector_no_reflector(
    script: Script, audits: list[dict[str, Any]]
):
    script.on("Proposal", {"keep_base": True})

    report = await ContrastiveRefiner(
        SURFACE, ScriptedAgent(), llm_service=object()
    ).refine(TASK, BASE, k=2)

    assert not report.changed
    assert report.finals == ()
    assert report.choice is None
    assert report.adopted_label == "base1"
    assert report.executions == 2  # the k base runs only
    assert report.llm_calls == 4  # 2k proposals
    assert script.prompts("Composition") == []


async def test_a_crashing_run_is_evidence_not_an_abort(
    script: Script, audits: list[dict[str, Any]]
):
    crash = {
        "edits": [
            {"component": "guardrails", "text": "explode", "moment": "base1 was slow"}
        ]
    }
    script.on("Proposal", proposals(crash, DOMAIN_EDIT))
    script.on("Composition", {"decisions": [MERGE["decisions"][1]]})
    script.on("_Verdict", choose("final1", ["base1", "final1"]))
    script.on("Reflection", {"edits": [], "lesson": None})

    report = await ContrastiveRefiner(
        SURFACE, ScriptedAgent(), llm_service=object()
    ).refine(TASK, BASE)

    crashed = report.probes["procedure1"]
    assert not crashed.delivered
    assert crashed.error == "RuntimeError: tool crashed"
    assert "DELIVERED NOTHING" in script.prompts("Composition")[0]
    assert report.adopted == {**BASE, "skills/ledger": BALANCE}


async def test_a_lesson_the_record_does_not_support_is_not_stored(
    script: Script, audits: list[dict[str, Any]]
):
    confounded = {
        "edits": [{**REFLECTION["edits"][0], "verdict": "confounded"}],
        "lesson": REFLECTION["lesson"],
    }
    script.on("Proposal", proposals(PROCEDURE_EDIT, DOMAIN_EDIT))
    script.on("Composition", MERGE)
    script.on("_Verdict", choose("final1", ["base1", "final1"]))
    script.on("Reflection", confounded)
    store = InMemoryPatternStore()

    report = await ContrastiveRefiner(
        SURFACE, ScriptedAgent(), llm_service=object(), pattern_store=store
    ).refine(TASK, BASE)

    assert report.edit_verdicts[0].verdict.value == "confounded"
    assert report.lesson is None and report.pattern_id is None
    assert await store.list_patterns() == []


async def test_an_edit_called_helpful_but_not_adopted_teaches_nothing(
    script: Script, audits: list[dict[str, Any]]
):
    script.on("Proposal", proposals(PROCEDURE_EDIT, {"keep_base": True}))
    script.on("Composition", {"decisions": [MERGE["decisions"][0]]})
    script.on("_Verdict", choose("base1", ["base1", "final1"]))
    script.on("Reflection", REFLECTION)
    store = InMemoryPatternStore()

    report = await ContrastiveRefiner(
        SURFACE, ScriptedAgent(), llm_service=object(), pattern_store=store
    ).refine(TASK, BASE)

    assert not report.changed
    assert report.edit_verdicts[0].verdict.value == "confounded"
    assert report.lesson is None and report.pattern_id is None
    assert await store.list_patterns() == []


async def test_earlier_lessons_reach_the_next_refinement_as_data(
    script: Script, audits: list[dict[str, Any]]
):
    script.on("Proposal", proposals(PROCEDURE_EDIT, DOMAIN_EDIT))
    script.on("Composition", MERGE)
    script.on("_Verdict", choose("final1", ["base1", "final1"]))
    script.on("Reflection", REFLECTION)
    refiner = ContrastiveRefiner(
        SURFACE,
        ScriptedAgent(),
        llm_service=object(),
        pattern_store=InMemoryPatternStore(),
    )

    await refiner.refine(TASK, BASE)
    first_round = len(script.prompts("Proposal"))
    await refiner.refine(TASK, BASE)

    assert "(none recorded yet)" in script.prompts("Proposal")[0]
    later = script.prompts("Proposal")[first_round]
    assert "When: a deliverable carries a total" in later
    assert "(none recorded yet)" not in later


async def test_a_lesson_seen_once_is_withheld_when_the_refiner_asks_for_two(
    script: Script, audits: list[dict[str, Any]]
):
    script.on("Proposal", proposals(PROCEDURE_EDIT, DOMAIN_EDIT))
    script.on("Composition", MERGE)
    script.on("_Verdict", choose("final1", ["base1", "final1"]))
    script.on("Reflection", REFLECTION)
    refiner = ContrastiveRefiner(
        SURFACE,
        ScriptedAgent(),
        llm_service=object(),
        pattern_store=InMemoryPatternStore(),
        min_lesson_observations=2,
    )

    await refiner.refine(TASK, BASE)
    second = len(script.prompts("Proposal"))
    await refiner.refine(TASK, BASE)
    third = len(script.prompts("Proposal"))
    await refiner.refine(TASK, BASE)

    # Learned once: still withheld. Learned again by the second run: shown.
    assert "(none recorded yet)" in script.prompts("Proposal")[second]
    assert "Lesson (observed 2x)" in script.prompts("Proposal")[third]


async def test_finals_only_selection_leaves_the_unchanged_runs_out(
    script: Script, audits: list[dict[str, Any]]
):
    script.on("Proposal", proposals(PROCEDURE_EDIT, DOMAIN_EDIT))
    script.on("Composition", MERGE)
    script.on("Reflection", {"edits": [], "lesson": None})

    report = await ContrastiveRefiner(
        SURFACE, ScriptedAgent(), llm_service=object(), select_from="finals"
    ).refine(TASK, BASE)

    # One composed result and no competitor: delivered without a selector call.
    assert report.choice is not None and report.choice.decided_by == "single"
    assert report.adopted_label == "final1"
    assert script.prompts("_Verdict") == []


async def test_a_failed_selector_keeps_the_unchanged_configuration(
    script: Script, audits: list[dict[str, Any]]
):
    script.on("Proposal", proposals(PROCEDURE_EDIT, DOMAIN_EDIT))
    script.on("Composition", MERGE)
    script.on("_Verdict", {"why": "", "choice": "none of them"})
    script.on("Reflection", {"edits": [], "lesson": None})

    report = await ContrastiveRefiner(
        SURFACE, ScriptedAgent(), llm_service=object()
    ).refine(TASK, BASE)

    assert report.choice is not None and report.choice.decided_by == "fallback"
    assert report.adopted_label == "base1"
    assert not report.changed
