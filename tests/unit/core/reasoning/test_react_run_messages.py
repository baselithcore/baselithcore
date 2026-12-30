"""Both ReAct loops take in what their user adds mid-run."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.orchestration.checkpoint import (
    Checkpoint,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.limits import LoopBudget, LoopLimits
from baselith.core.orchestration.run_inbox import new_entry
from baselith.core.reasoning.react import ReActAgent, ToolDefinition
from baselith.core.services.llm.messages import Message
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall

pytestmark = pytest.mark.unit


async def _look(**_: Any) -> str:
    return "saw it"


class _LLM:
    """Either loop's service; the user speaks while call ``speaks_at`` is served."""

    supports_messages = True

    def __init__(self, manager: Any, turns: list[str], speaks_at: int = 1) -> None:
        self.config = SimpleNamespace(enable_native_tools=True)
        self.provider = SimpleNamespace(supports_native_tools=True)
        self._manager, self._turns, self._speaks_at = manager, turns, speaks_at
        self.prompts: list[str] = []
        self.roles: list[list[str]] = []

    async def _serve(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if len(self.prompts) == self._speaks_at:
            await self._manager.add_user_message(new_entry("m1", "in metres please"))
        return self._turns.pop(0)

    async def generate_messages(self, messages: list[Message], **_: Any) -> LLMResult:
        self.roles.append([m.role for m in messages])
        turn = await self._serve("\n".join(m.text for m in messages))
        if turn == "look":
            return LLMResult(tool_calls=[ToolCall(id="t", name="look", arguments={})])
        return LLMResult(text=turn)

    async def generate_response(self, prompt: str, **_: Any) -> str:
        turn = await self._serve(prompt)
        return "Action: look()" if turn == "look" else f"Final Answer: {turn}"


@pytest.fixture(params=[True, False], ids=["native", "text"])
def native(request: pytest.FixtureRequest) -> bool:
    return bool(request.param)


async def _run(native: bool, turns: list[str], **kwargs: Any) -> tuple[_LLM, Any]:
    store, run = InMemoryCheckpointStore(), Checkpoint(run_id="r")
    await store.save(run)
    manager = CheckpointManager(store, run)
    llm = _LLM(manager, turns)
    agent = ReActAgent(
        tools=[
            ToolDefinition(name="look", fn=_look, description="d", category="read_only")
        ],
        llm_service=llm,
        native_tools=native,
        checkpoint=manager,
        **kwargs,
    )
    return llm, await agent.run("how tall?")


async def test_the_next_call_carries_it(native: bool) -> None:
    llm, result = await _run(native, ["look", "30 m"])
    assert result.final_answer == "30 m"
    assert ["metres" in prompt for prompt in llm.prompts] == [False, True]


async def test_an_answer_that_missed_it_is_not_final(native: bool) -> None:
    llm, result = await _run(native, ["98 ft", "30 m"])
    assert result.final_answer == "30 m" and result.iterations_used == 2
    assert "98 ft" in llm.prompts[1] and "metres" in llm.prompts[1]
    if native:
        assert llm.roles[1] == ["user", "assistant", "user"]


@pytest.mark.parametrize("capped_by", ["loop", "budget"])
async def test_without_room_the_answer_stands(native: bool, capped_by: str) -> None:
    kwargs: dict[str, Any] = {"max_iterations": 1}
    if capped_by == "budget":
        limits = LoopLimits(max_iterations=1)
        kwargs = {"max_iterations": 5, "loop_budget": LoopBudget(limits=limits)}
    _, result = await _run(native, ["98 ft"], **kwargs)
    assert result.final_answer == "98 ft" and not result.hit_limit


async def test_free_text_without_an_action_is_held_too() -> None:
    class _Prose(_LLM):
        async def generate_response(self, prompt: str, **_: Any) -> str:
            return await self._serve(prompt)

    store, run = InMemoryCheckpointStore(), Checkpoint(run_id="r")
    await store.save(run)
    manager = CheckpointManager(store, run)
    llm = _Prose(manager, ["It is 98 ft tall.", "It is 30 m tall."])
    agent = ReActAgent(
        tools=[], llm_service=llm, native_tools=False, checkpoint=manager
    )
    assert "30 m" in (await agent.run("how tall?")).final_answer
