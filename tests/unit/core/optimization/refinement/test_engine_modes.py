"""Width, depth, argument checks and what never gets adopted."""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.optimization.refinement import (
    ContrastiveRefiner,
)

from .conftest import Script
from .scenario import (
    BALANCE,
    BASE,
    DOMAIN_EDIT,
    MERGE,
    PROCEDURE_EDIT,
    RECOMPUTE,
    SURFACE,
    TASK,
    ScriptedAgent,
    choose,
    proposals,
)


async def test_parallel_width_stays_inside_its_bounds(
    script: Script, audits: list[dict[str, Any]]
):
    k = 3
    script.on("Proposal", proposals(PROCEDURE_EDIT, DOMAIN_EDIT))
    script.on("Composition", MERGE)
    script.on("_Verdict", {"why": "", "choice": "A"})
    script.on("Reflection", {"edits": [], "lesson": None})

    report = await ContrastiveRefiner(
        SURFACE, ScriptedAgent(), llm_service=object()
    ).refine(TASK, BASE, k=k)

    assert report.finals == ("final1", "final2", "final3")
    assert report.overlap == 1.0  # every composer landed on the same bundle
    # Three base runs, then one run per distinct bundle: identical proposals
    # and identical compositions reuse a run instead of buying another.
    assert report.executions == 6
    assert report.llm_calls == 6 + 3 + 1 + 1
    proposal = script.prompts("Proposal")[0]
    assert "one of 3 authors on this lens" in proposal
    assert "one of 3 composers" in script.prompts("Composition")[0]


async def test_sequential_depth_edits_the_previous_checkpoint(
    script: Script, audits: list[dict[str, Any]]
):
    def by_round(prompt: str) -> dict[str, Any]:
        if "This is round 2 of 2" in prompt:
            if "You own how the agent works" in prompt:
                return {"keep_base": True}
            return DOMAIN_EDIT
        return proposals(PROCEDURE_EDIT, {"keep_base": True})(prompt)

    def compositions(prompt: str) -> dict[str, Any]:
        if "checkpoint 2 of 2" in prompt:
            return {
                "decisions": [
                    {
                        "component": "skills/ledger",
                        "source": "domain2",
                        "evidence": "domain2 listed the unbalanced row",
                    }
                ]
            }
        return {"decisions": [MERGE["decisions"][0]]}

    script.on("Proposal", by_round)
    script.on("Composition", compositions)
    script.on("_Verdict", lambda prompt: {"why": "", "choice": "A"})
    script.on("Reflection", {"edits": [], "lesson": None})

    report = await ContrastiveRefiner(
        SURFACE, ScriptedAgent(), llm_service=object()
    ).refine(TASK, BASE, k=2, mode="sequential")

    assert report.finals == ("checkpoint1", "checkpoint2")
    by_label = {stage.label: stage for stage in report.stages}
    assert by_label["checkpoint1"].bundle == {**BASE, "guardrails": RECOMPUTE}
    assert by_label["domain2"].parent == "checkpoint1"
    assert by_label["checkpoint2"].parent == "checkpoint1"
    # The second checkpoint builds on the first: both edits survive.
    assert by_label["checkpoint2"].bundle == {
        **BASE,
        "guardrails": RECOMPUTE,
        "skills/ledger": BALANCE,
    }
    round_two = next(p for p in script.prompts("Proposal") if "round 2 of 2" in p)
    assert "Earlier rounds on this same work" in round_two
    assert "### Candidate `checkpoint1` (composition)" in round_two
    assert "It is the last" in script.prompts("Composition")[1]
    # Two base runs, one per distinct edited bundle: each checkpoint equals a
    # proposal that already ran, so it reuses that run.
    assert report.executions == 4
    assert report.llm_calls == 4 + 2 + 1 + 1


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"task": " "}, "task must not be empty"),
        ({"k": 0}, "k must be between 1 and 8"),
        ({"k": 9}, "k must be between 1 and 8"),
        ({"mode": "wide"}, "mode must be"),
        ({"base": {"memory": "x"}}, "breaks its own surface"),
    ],
)
async def test_bad_arguments_are_refused_before_anything_runs(
    script: Script, kwargs: dict[str, Any], message: str
):
    agent = ScriptedAgent()
    arguments: dict[str, Any] = {"task": TASK, "base": BASE} | kwargs
    task, base = arguments.pop("task"), arguments.pop("base")

    with pytest.raises(ValueError, match=message):
        await ContrastiveRefiner(SURFACE, agent, llm_service=object()).refine(
            task, base, **arguments
        )

    assert agent.bundles == [] and script.calls == []


def test_the_refiner_refuses_nonsense_limits():
    with pytest.raises(ValueError, match="max_concurrency"):
        ContrastiveRefiner(SURFACE, ScriptedAgent(), max_concurrency=0)
    with pytest.raises(ValueError, match="max_evidence_chars"):
        ContrastiveRefiner(SURFACE, ScriptedAgent(), max_evidence_chars=10)
    with pytest.raises(ValueError, match="min_lesson_observations"):
        ContrastiveRefiner(SURFACE, ScriptedAgent(), min_lesson_observations=0)


async def test_a_composed_bundle_equal_to_the_base_does_not_compete_twice(
    script: Script, audits: list[dict[str, Any]]
):
    compositions = iter([{"keep_base": True}, MERGE])
    script.on("Proposal", proposals(PROCEDURE_EDIT, DOMAIN_EDIT))
    script.on("Composition", lambda _prompt: next(compositions))
    script.on("_Verdict", {"why": "", "choice": "A"})
    script.on("Reflection", {"edits": [], "lesson": None})

    report = await ContrastiveRefiner(
        SURFACE, ScriptedAgent(), llm_service=object()
    ).refine(TASK, BASE, k=2)

    assert report.finals == ("final1", "final2")
    assert report.choice is not None
    # final1 is the base again: the base runs already stand for it.
    assert sorted(report.choice.id_map.values()) == ["base1", "base2", "final2"]
    assert "final1" not in report.probes
    assert report.overlap < 1.0


async def test_a_change_that_delivers_what_the_base_delivered_is_not_adopted(
    script: Script, audits: list[dict[str, Any]]
):
    cosmetic = {
        "edits": [
            {
                "component": "system_prompt",
                "text": "You reconcile ledgers carefully.",
                "moment": "base1 reported 41 without saying how",
            }
        ]
    }
    script.on("Proposal", proposals(cosmetic, {"keep_base": True}))
    script.on(
        "Composition",
        {
            "decisions": [
                {
                    "component": "system_prompt",
                    "source": "procedure1",
                    "evidence": "procedure1 delivered a total",
                }
            ]
        },
    )
    script.on("_Verdict", choose("final1", ["base1", "final1"]))
    script.on("Reflection", {"edits": [], "lesson": None})

    report = await ContrastiveRefiner(
        SURFACE, ScriptedAgent(), llm_service=object()
    ).refine(TASK, BASE)

    # The selector picked the composed run, but its result is base1's result.
    assert report.choice is not None and report.choice.label == "final1"
    assert report.probes["final1"].output == report.probes["base1"].output
    assert not report.changed
    assert report.adopted == BASE
    assert report.adopted_label == "base1"
    assert audits == []
