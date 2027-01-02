"""A typed agent takes in what its user adds mid-run, and replays it where it was."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from baselith.core.agent import Agent
from baselith.core.orchestration.budget_context import (
    activate_budget,
    deactivate_budget,
)
from baselith.core.orchestration.checkpoint import (
    Checkpoint,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_scope import bind_checkpoint
from baselith.core.orchestration.limits import LoopBudget, LoopLimits
from baselith.core.orchestration.run_inbox import MESSAGE_LABEL, new_entry
from baselith.core.reasoning.react import ToolDefinition
from baselith.core.services.llm.messages import Message, ToolUseBlock
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall

pytestmark = pytest.mark.unit


class _Crash(RuntimeError):
    pass


def _call(n: int) -> LLMResult:
    call = ToolCall(id=f"t{n}", name="look", arguments={"n": n})
    block = ToolUseBlock(id=call.id, name=call.name, input=call.arguments)
    return LLMResult(
        text=None,
        tool_calls=[call],
        message=Message(role="assistant", content=[block]),
    )


def _say(text: str) -> LLMResult:
    return LLMResult(text=text, tool_calls=[], message=Message.assistant(text))


class _Model:
    """Serves ``turns``; before a turn it runs the hook listed for it."""

    supports_messages = True

    def __init__(self, *turns: Any, during: dict[int, Any] | None = None) -> None:
        self._turns = list(turns)
        self._during = during or {}
        self.sent: list[list[Message]] = []

    async def generate_messages(self, messages: list[Message], **_: Any) -> Any:
        self.sent.append(list(messages))
        hook = self._during.get(len(self.sent))
        if hook is not None:
            await hook()
        turn = self._turns.pop(0)
        if turn is _Crash:
            raise _Crash
        return turn

    def reads(self) -> list[list[str]]:
        """Which of the test's messages each call carried."""
        return [
            [w for w in ("alpha", "beta") if any(w in m.text for m in call)]
            for call in self.sent
        ]


class _Run:
    def __init__(self) -> None:
        self.store = InMemoryCheckpointStore()
        self.manager: CheckpointManager
        self.looked: list[int] = []

    async def start(self) -> _Run:
        run = Checkpoint(run_id="r", query="q")
        await self.store.save(run)
        self.manager = CheckpointManager(self.store, run)
        return self

    async def resume(self) -> None:
        state = await self.store.load("r")
        assert state is not None
        self.manager = CheckpointManager(self.store, state)

    def say(self, *words: str) -> Any:
        async def hook() -> None:
            for word in words:
                await self.manager.add_user_message(new_entry(word, word))

        return hook

    def agent(self, model: Any, **kwargs: Any) -> Agent[Any]:
        def look(n: int) -> str:
            self.looked.append(n)
            return f"saw {n}"

        tool = ToolDefinition(name="look", fn=look, description="d")
        return Agent("a", tools=[tool], llm_service=model, **kwargs)

    async def go(self, model: Any, **kwargs: Any) -> Any:
        agent = self.agent(model, **kwargs)
        return await agent.run("the task", checkpoint=self.manager)


@pytest.fixture
async def run() -> _Run:
    return await _Run().start()


async def test_the_next_model_call_carries_it(run: _Run) -> None:
    model = _Model(_call(1), _say("done"), during={1: run.say("alpha")})
    result = await run.go(model)
    assert result.output == "done" and model.reads() == [[], ["alpha"]]
    last = model.sent[1][-1]
    assert last.role == "user" and MESSAGE_LABEL in last.text
    assert [m.role for m in model.sent[1]] == ["user", "assistant", "user"]


async def test_an_answer_that_missed_it_is_not_final(run: _Run) -> None:
    model = _Model(_say("first"), _say("second"), during={1: run.say("alpha")})
    result = await run.go(model)
    assert result.output == "second" and model.reads() == [[], ["alpha"]]


async def test_the_last_turn_keeps_its_answer(run: _Run) -> None:
    model = _Model(_say("first"), during={1: run.say("alpha")})
    result = await run.go(model, max_iterations=1)
    assert result.output == "first"
    assert run.manager.checkpoint.plugin_data["user_messages"][0]["read_at"] is None


async def test_a_spent_budget_keeps_the_answer(run: _Run) -> None:
    model = _Model(_say("first"), during={1: run.say("alpha")})
    budget = LoopBudget(limits=LoopLimits(max_iterations=1))
    token = activate_budget(budget)
    try:
        result = await run.go(model)
    finally:
        deactivate_budget(token)
    assert result.output == "first"


async def test_a_typed_answer_is_reopened_too(run: _Run) -> None:
    class Out(BaseModel):
        value: int

    model = _Model(
        _say('{"value": 1}'), _say('{"value": 2}'), during={1: run.say("alpha")}
    )
    result = await run.go(model, output_type=Out)
    assert result.output.value == 2


async def test_an_agent_without_a_checkpoint_joins_the_ambient_run(run: _Run) -> None:
    await run.say("alpha")()
    model = _Model(_say("done"))
    with bind_checkpoint(run.manager):
        await run.agent(model).run("the task")
    assert model.reads() == [["alpha"]]
    assert len(run.manager.checkpoint.steps) == 1, "the turn was not recorded"


class TestReplay:
    async def test_each_message_returns_to_the_turn_that_carried_it(
        self, run: _Run
    ) -> None:
        crashed = _Model(
            _call(1),
            _call(2),
            _call(3),
            _Crash,
            during={1: run.say("alpha"), 3: run.say("beta")},
        )
        with pytest.raises(_Crash):
            await run.go(crashed)
        assert crashed.reads() == [[], ["alpha"], ["alpha"], ["alpha", "beta"]]
        await run.resume()
        resumed = _Model(_say("done"))
        result = await run.go(resumed)
        assert result.output == "done"
        assert resumed.sent == [crashed.sent[-1]], "a recorded turn was asked again"
        assert run.looked == [1, 2, 3]

    async def test_a_message_sent_while_it_was_down_is_read_when_live(
        self, run: _Run
    ) -> None:
        with pytest.raises(_Crash):
            await run.go(_Model(_call(1), _call(2), _Crash))
        await run.resume()
        await run.say("alpha", "beta")()
        resumed = _Model(_say("done"))
        await run.go(resumed)
        assert resumed.reads() == [["alpha", "beta"]] and run.looked == [1, 2]

    async def test_a_reopened_answer_replays_through_its_continuation(
        self, run: _Run
    ) -> None:
        with pytest.raises(_Crash):
            await run.go(
                _Model(_say("one"), _call(1), _Crash, during={1: run.say("alpha")})
            )
        await run.resume()
        resumed = _Model(_say("done"))
        result = await run.go(resumed)
        assert result.output == "done" and len(resumed.sent) == 1
        assert run.looked == [1]

    async def test_a_replayed_answer_is_not_reopened_by_a_later_message(
        self, run: _Run
    ) -> None:
        await run.go(_Model(_say("one")))
        await run.resume()
        await run.say("alpha")()
        resumed = _Model()
        assert (await run.go(resumed)).output == "one" and resumed.sent == []

    async def test_inside_a_scope_as_well(self, run: _Run) -> None:
        async def go(model: _Model) -> Any:
            scope = run.manager.scope("task", 1)
            return await run.agent(model).run("the task", checkpoint=scope)

        with pytest.raises(_Crash):
            await go(_Model(_call(1), _Crash, during={1: run.say("alpha")}))
        await run.resume()
        resumed = _Model(_say("done"))
        await go(resumed)
        assert resumed.reads() == [["alpha"]] and run.looked == [1]
