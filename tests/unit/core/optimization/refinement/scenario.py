"""The ledger scenario the engine tests share: one agent, scripted answers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from baselith.core.evaluation.blind_selection import anonymous_ids
from baselith.core.optimization.refinement import Execution, Surface

SURFACE = Surface(
    always_on=("system_prompt", "guardrails"), on_demand_prefixes=("skills/",)
)
BASE = {"system_prompt": "You reconcile ledgers.", "guardrails": "Never guess."}
TASK = "Sum the ledger and report the total."
RECOMPUTE = "Never guess. Recompute the total from the rows."
BALANCE = "Debits must equal credits; list the rows that do not."


class ScriptedAgent:
    """A deterministic executor: the answer depends on the bundle it is given."""

    def __init__(self) -> None:
        self.bundles: list[dict[str, str]] = []

    async def __call__(self, bundle: Mapping[str, str], task: str) -> Execution:
        self.bundles.append(dict(bundle))
        if "explode" in bundle.get("guardrails", ""):
            raise RuntimeError("tool crashed")
        total = 42 if "Recompute" in bundle.get("guardrails", "") else 41
        note = " (1 unbalanced row)" if "skills/ledger" in bundle else ""
        return Execution(
            output=f"total: {total}{note}",
            trajectory=f"read rows; guardrails={bundle.get('guardrails', '')[:20]}",
            cost_usd=0.01,
        )


def proposals(procedure: dict[str, Any], domain: dict[str, Any]) -> Any:
    """Answer a proposal request by the lens named in its prompt."""

    def answer(prompt: str) -> dict[str, Any]:
        return procedure if "You own how the agent works" in prompt else domain

    return answer


PROCEDURE_EDIT = {
    "edits": [
        {
            "component": "guardrails",
            "text": RECOMPUTE,
            "moment": "base1 summed by hand and reported 41",
        }
    ]
}
DOMAIN_EDIT = {
    "edits": [
        {
            "component": "skills/ledger",
            "text": BALANCE,
            "moment": "base1 never checked that the ledger balances",
        }
    ]
}
MERGE = {
    "decisions": [
        {
            "component": "guardrails",
            "source": "procedure1",
            "evidence": "procedure1 recomputed and reported 42",
        },
        {
            "component": "skills/ledger",
            "source": "domain1",
            "evidence": "domain1 listed the unbalanced row",
        },
    ]
}
REFLECTION = {
    "edits": [
        {
            "component": "guardrails",
            "candidates": ["procedure1", "final1"],
            "change": "added a recompute rule",
            "observed": "procedure1 reported 42 where base1 reported 41",
            "verdict": "helped",
        }
    ],
    "lesson": {
        "cue": "a deliverable carries a total and the lines it sums",
        "lesson": "in guardrails, require the total to be recomputed from the lines",
        "evidence": "the guardrails entry: 41 became 42 once the rule was present",
        "confidence": "medium",
    },
}


def choose(label: str, labels: list[str]) -> dict[str, str]:
    """The selector's answer that picks ``label`` out of ``labels``."""
    id_map = anonymous_ids(labels, seed=TASK)
    anon = next(a for a, known in id_map.items() if known == label)
    return {"why": "recomputed total matches the rows", "choice": anon}
