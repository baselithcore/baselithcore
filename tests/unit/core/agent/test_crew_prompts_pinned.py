"""The exact prompts a crew sends today, pinned so no later change moves them.

A crew threads each task's output into the next task's prompt, and in the
hierarchical process a manager writes a brief and reviews the deliverable. The
text of those prompts is observable behaviour of a stable package; these tests
state it literally, so a change that alters it has to say so.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from baselith.core.agent import RAW_HANDOFF, Agent, Crew, Task
from baselith.core.services.llm.tool_calling import LLMResult

pytestmark = [pytest.mark.unit]

REVISE_JSON = (
    '{"reasoning": "missing data", "verdict": "REVISE",'
    ' "feedback": "add concrete numbers"}'
)
APPROVED_JSON = '{"reasoning": "solid work", "verdict": "APPROVED"}'


def _svc(*texts: str) -> AsyncMock:
    svc = AsyncMock()
    svc.generate = AsyncMock(side_effect=[LLMResult(text=t) for t in texts])
    return svc


def _prompts(svc: AsyncMock) -> list[str]:
    return [call.args[0] for call in svc.generate.await_args_list]


@pytest.fixture(params=["argument", "setting"])
def raw(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """Keyword arguments that ask for the raw hand-off, spelled both ways.

    The prompts below are pinned under an explicit ``raw``, so they stay true
    whatever the default of the deployment setting becomes.
    """
    if request.param == "argument":
        return {"handoff": RAW_HANDOFF}
    from baselith.core.config import orchestration as cfg

    monkeypatch.setenv("ORCHESTRATOR_CREW_HANDOFF", "raw")
    monkeypatch.setattr(cfg, "_orchestration_config", None)
    return {}


class TestPromptsArePinned:
    """Characterization: today's prompts, kept under an explicit ``raw``."""

    async def test_sequential_prompts(self, raw):
        svc = _svc("ALPHA", "BETA", "GAMMA")
        crew = Crew(
            agents=[Agent(llm_service=svc)],
            tasks=[
                Task("one {x}", expected_output="eo"),
                Task("two"),
                Task("three"),
            ],
            **raw,
        )

        await crew.run(inputs={"x": "X"})

        assert _prompts(svc) == [
            "user: one X\n\nExpected output: eo",
            "user: two\n\nContext from previous tasks:\n[task-0]\nALPHA",
            "user: three\n\nContext from previous tasks:\n[task-0]\nALPHA"
            "\n\n[task-1]\nBETA",
        ]

    async def test_hierarchical_prompts(self, raw):
        worker, manager = _svc("draft", "final"), _svc("brief1", REVISE_JSON)
        crew = Crew(
            agents=[Agent(llm_service=worker)],
            tasks=[Task("write")],
            process="hierarchical",
            manager=Agent(llm_service=manager),
            **raw,
        )

        await crew.run()

        assert _prompts(worker) == [
            "user: write\n\nDelegation brief from the crew manager:\nbrief1",
            "user: write\n\nDelegation brief from the crew manager:\nbrief1"
            "\n\nReviewer feedback — address it and produce the final version:"
            "\nadd concrete numbers",
        ]
        brief, review = _prompts(manager)
        assert brief == (
            "user: You are the crew manager. Delegate the following task to the "
            "assigned specialist. Write a short, actionable delegation brief: "
            "the goal, key constraints, and what a strong deliverable looks "
            "like.\n\nTask:\nwrite\n\nReply with the brief only."
        )
        assert review == (
            "user: You are the crew manager reviewing a specialist's "
            "deliverable.\n\nTask:\nwrite\n\nDeliverable:\ndraft\n\nReply with "
            'STRICT JSON only, reasoning first, in exactly this shape:\n{"reasoning"'
            ': "<your assessment>", "verdict": "APPROVED" | "REVISE", '
            '"feedback": "<what to change — required when verdict is REVISE>"}'
        )

    async def test_hierarchical_second_task_sees_the_first_output_raw(self, raw):
        worker = _svc("one", "two")
        manager = _svc("b1", APPROVED_JSON, "b2", APPROVED_JSON)
        crew = Crew(
            agents=[Agent(llm_service=worker)],
            tasks=[Task("t1"), Task("t2")],
            process="hierarchical",
            manager=Agent(llm_service=manager),
            **raw,
        )

        await crew.run()

        assert _prompts(worker)[1] == (
            "user: t2\n\nContext from previous tasks:\n[task-0]\none"
            "\n\nDelegation brief from the crew manager:\nb2"
        )

    async def test_parallel_prompts_carry_no_context(self, raw):
        svc = _svc("a", "b")
        crew = Crew(
            agents=[Agent(llm_service=svc)],
            tasks=[Task("p1"), Task("p2")],
            process="parallel",
            **raw,
        )

        await crew.run()

        assert sorted(_prompts(svc)) == ["user: p1", "user: p2"]
