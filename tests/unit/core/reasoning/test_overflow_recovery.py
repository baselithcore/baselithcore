"""A run whose conversation outgrows the model's window goes on, shortened."""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.agent import Agent
from baselith.core.orchestration.checkpoint import (
    Checkpoint,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.reasoning.history import message_token_size
from baselith.core.reasoning.overflow_recovery import (
    MAX_SHORTENINGS,
    send_fitting,
    shorten_history,
)
from baselith.core.reasoning.react import ReActAgent, ToolDefinition
from baselith.core.services.llm.errors import LLMContextOverflowError
from baselith.core.services.llm.messages import (
    Message,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
)
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall

pytestmark = pytest.mark.unit

TASK = "Summarise the reports. " * 20


def _size(history: list[Message]) -> int:
    return sum(message_token_size(message) for message in history)


class _Window:
    """A model that rejects a conversation above ``limit`` estimated tokens."""

    supports_messages = True

    def __init__(self, limit: int, script: list[LLMResult]) -> None:
        self.limit = limit
        self.script = list(script)
        self.rejected = 0
        self.answered: list[list[Message]] = []

    async def generate_messages(self, messages: list[Message], **_: Any) -> LLMResult:
        if _size(messages) > self.limit:
            self.rejected += 1
            raise LLMContextOverflowError("prompt is too long", status_code=400)
        self.answered.append(messages)
        return self.script.pop(0)


def _call(n: int) -> LLMResult:
    return LLMResult(
        text="", tool_calls=[ToolCall(id=f"c{n}", name="fetch", arguments={"n": n})]
    )


def _fetch(chars: int = 6000) -> ToolDefinition:
    async def fetch(n: int) -> str:
        return f"report {n} " + "lorem ipsum " * (chars // 12) + f" end {n}"

    return ToolDefinition("fetch", fetch, "d", category="read_only")


def _turns(count: int, chars: int = 6000) -> list[Message]:
    history = [Message.user(TASK)]
    for n in range(count):
        history.append(
            Message(
                role="assistant",
                content=[ToolUseBlock(id=f"c{n}", name="fetch", input={"n": n})],
            )
        )
        history.append(
            Message.tool_results(
                [ToolResultBlock(tool_use_id=f"c{n}", content=f"{n} " + "word " * 1200)]
            )
        )
    return history


def test_older_results_go_first_and_no_call_loses_its_answer() -> None:
    history = _turns(6)
    shorter = shorten_history(history)

    assert shorter is not None
    assert _size(shorter) <= _size(history) // 2
    assert shorter[0] == history[0]
    assert shorter[-1] == history[-1]
    assert [m.role for m in shorter] == [m.role for m in history]
    ids = [b.tool_use_id for m in shorter for b in m.content if hasattr(b, "is_error")]
    assert ids == [f"c{n}" for n in range(6)]


def test_one_huge_newest_result_loses_its_middle() -> None:
    shorter = shorten_history(_turns(1))

    assert shorter is not None
    block = shorter[-1].content[0]
    assert isinstance(block, ToolResultBlock)
    assert block.content.startswith("0 word")
    assert "truncated" in block.content


def test_a_task_that_is_too_long_by_itself_is_left_alone() -> None:
    assert shorten_history([Message.user("word " * 5000)]) is None


def test_the_task_is_kept_when_earlier_turns_come_before_it() -> None:
    earlier = [
        Message.user("old question " * 500),
        Message(role="assistant", content=[TextBlock(text="old answer " * 500)]),
    ]
    history = [*earlier, *_turns(1)]
    shorter = shorten_history(history, protect=frozenset({2}))

    assert shorter is not None
    assert shorter[2] == history[2]
    assert _size(shorter[:1]) < _size(history[:1]) or _size(shorter[1:2]) < _size(
        history[1:2]
    )


async def test_it_gives_up_after_a_few_attempts_with_the_providers_error() -> None:
    model = _Window(1, [])
    with pytest.raises(LLMContextOverflowError):
        await send_fitting(model.generate_messages, _turns(6))
    assert 1 < model.rejected <= MAX_SHORTENINGS + 1


async def test_a_typed_agent_finishes_and_does_not_overflow_again() -> None:
    script = [*(_call(n) for n in range(6)), LLMResult(text="done")]
    model = _Window(5000, script)
    agent = Agent(tools=[_fetch()], llm_service=model, max_iterations=10)

    result = await agent.run(TASK)

    assert result.output == "done"
    assert 1 <= model.rejected <= 3  # not once per turn after the first
    assert all(sent[0].text == TASK for sent in model.answered)
    # the run's own record stays whole
    assert "[compacted]" not in str(result.messages)
    assert len(result.messages) == 14


async def test_the_prompt_survives_behind_a_long_earlier_conversation() -> None:
    earlier = [
        Message.user("old question " * 900),
        Message(role="assistant", content=[TextBlock(text="old answer " * 900)]),
    ]
    prompt = "Now compare them, item by item. " * 40
    model = _Window(3000, [LLMResult(text="done")])

    await Agent(llm_service=model).run(prompt, history=earlier)

    assert model.rejected
    assert model.answered[0][2].text == prompt


async def test_a_run_that_fits_is_sent_untouched() -> None:
    model = _Window(10**9, [_call(0), LLMResult(text="done")])
    result = await Agent(tools=[_fetch()], llm_service=model).run(TASK)
    assert model.answered[-1] == result.messages[:-1]


async def test_a_resumed_run_goes_on_from_the_shortened_conversation() -> None:
    """The recorded turns were answered on top of it, signed thinking included."""
    store = InMemoryCheckpointStore()
    checkpoint = Checkpoint(run_id="run-1", query="q")
    await store.save(checkpoint)
    calls = [_call(n) for n in range(6)]
    first = _Window(5000, [*calls, LLMResult(text="done")])
    await Agent(tools=[_fetch()], llm_service=first, max_iterations=10).run(
        TASK, run_id="run-1", checkpoint=CheckpointManager(store, checkpoint)
    )
    assert first.rejected
    last_sent = first.answered[-1]

    # The process died before the last turn was recorded.
    loaded = await store.load("run-1")
    assert loaded is not None
    turns = [key for key in loaded.steps if "llm_turn" in key]
    assert len(turns) == 7
    del loaded.steps[turns[-1]]

    second = _Window(5000, [LLMResult(text="done")])
    result = await Agent(tools=[_fetch()], llm_service=second, max_iterations=10).run(
        TASK, run_id="run-1", checkpoint=CheckpointManager(store, loaded)
    )

    assert result.output == "done"
    assert second.answered == [last_sent]


async def test_a_react_agent_finishes_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BASELITH_REACT_HISTORY_MAX_TOKENS", "0")
    model = _Window(5000, [*(_call(n) for n in range(6)), LLMResult(text="done")])
    agent = ReActAgent(
        tools=[_fetch()], llm_service=model, native_tools=True, max_iterations=10
    )

    result = await agent.run(TASK)

    assert (result.final_answer, result.error) == ("done", None)
    assert 1 <= model.rejected <= 3
