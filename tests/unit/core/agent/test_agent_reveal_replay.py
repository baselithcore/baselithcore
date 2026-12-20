"""Deferred tools stay revealed across a durable resume.

``reveal_tools`` changes the specs offered on the *next* model turn, and a
model turn's recorded step is keyed by the specs it was offered. A resumed pass
replays the tool call that revealed a tool without running its body, so the
reveal never happened again: the following turn was offered a different tool
set, missed its recorded answer, and paid the model again (or diverged).
The reveal is therefore recorded with the step of the call that made it.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from baselith.core.agent import Agent
from baselith.core.orchestration.checkpoint import Checkpoint, CheckpointManager
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.reasoning.react import ToolDefinition
from tests.unit.core.agent.test_agent_turn_replay import (
    _answer,
    _calls,
    _Crash,
    _fresh,
    _Model,
    _reload,
)

pytestmark = pytest.mark.unit


class _Died(BaseException):
    """The process dies inside a tool (not an ``Exception``: nothing may absorb it)."""


class _Recording(_Model):
    """A model double that also records the tool names each turn was offered."""

    def __init__(self, turns: list[Any]) -> None:
        super().__init__(turns)
        self.offered: list[list[str]] = []

    async def generate_messages(self, messages: Any, **kwargs: Any) -> Any:
        self.offered.append(sorted(s.name for s in kwargs.get("tools") or ()))
        return await super().generate_messages(messages, **kwargs)


def _agent(model: _Model, *, die_in: str | None = None) -> Agent[Any]:
    holder: dict[str, Agent[Any]] = {}

    def weather(city: str) -> str:
        return f"{city}: sunny"

    def stocks(symbol: str) -> str:
        return f"{symbol}: 10"

    def find_tools(area: str) -> str:
        return ",".join(holder["agent"].reveal_tools(["stocks"]))

    async def slow(job: str) -> str:
        if die_in == "slow":
            raise _Died()
        return "done"

    agent: Agent[Any] = Agent(
        tools=[
            ToolDefinition(name=name, fn=fn, description="d", category="read_only")
            for name, fn in (
                ("weather", weather),
                ("stocks", stocks),
                ("find_tools", find_tools),
                ("slow", slow),
            )
        ],
        llm_service=model,
        loop_limits=None,
    )
    agent.defer_tools(["stocks"])
    holder["agent"] = agent
    return agent


FULL_SET = ["find_tools", "slow", "stocks", "weather"]
DEFERRED_SET = ["find_tools", "slow", "weather"]


@pytest.mark.asyncio
class TestResumeKeepsTheReveal:
    async def test_the_turn_after_a_replayed_reveal_is_offered_the_same_tools(
        self,
    ) -> None:
        store = InMemoryCheckpointStore()
        first = _Recording(
            [
                _calls(("find_tools", {"area": "finance"})),
                _calls(("stocks", {"symbol": "ACME"})),
                _Crash,
            ]
        )
        with pytest.raises(_Crash):
            await _agent(first).run("price?", checkpoint=await _fresh(store, "run-a"))
        assert first.offered == [DEFERRED_SET, FULL_SET, FULL_SET]

        resumed = _Recording([_answer("ACME is 10")])
        result = await _agent(resumed).run(
            "price?", checkpoint=await _reload(store, "run-a")
        )

        # Only the crashed third turn reached the model, offered what the
        # original pass offered it; the replayed turns did not run again.
        assert resumed.calls == 1
        assert resumed.offered == [FULL_SET]
        assert result.iterations == 3
        assert result.tool_calls_made == ["find_tools", "stocks"]

    async def test_a_reveal_made_before_a_mid_turn_crash_survives(self) -> None:
        """The reveal is recorded with its own call, not at the end of the turn."""
        store = InMemoryCheckpointStore()
        first = _Recording(
            [_calls(("find_tools", {"area": "f"}), ("slow", {"job": "j"}))]
        )
        with pytest.raises(_Died):
            await _agent(first, die_in="slow").run(
                "go", checkpoint=await _fresh(store, "run-b")
            )

        resumed = _Recording([_answer("ok")])
        await _agent(resumed).run("go", checkpoint=await _reload(store, "run-b"))

        # The replayed find_tools did not run, yet stocks is offered again.
        assert resumed.offered == [FULL_SET]

    async def test_the_record_is_json_and_survives_a_store_round_trip(self) -> None:
        store = InMemoryCheckpointStore()
        manager = await _fresh(store, "run-c")
        await _agent(
            _Recording([_calls(("find_tools", {"area": "f"})), _answer("ok")])
        ).run("go", checkpoint=manager)

        steps = [
            step
            for step in manager.checkpoint.steps.values()
            if step["tool_name"] == "find_tools"
        ]
        assert len(steps) == 1
        assert steps[0]["result"]["revealed"] == ["stocks"]
        json.dumps(steps[0]["result"])


@pytest.mark.asyncio
class TestNothingChangesOtherwise:
    async def test_without_a_checkpoint_the_reveal_works_as_before(self) -> None:
        model = _Recording([_calls(("find_tools", {"area": "f"})), _answer("done")])
        result = await _agent(model).run("go")

        assert model.offered == [DEFERRED_SET, FULL_SET]
        assert result.text == "done"

    async def test_a_step_that_revealed_nothing_stores_the_old_shape(self) -> None:
        store = InMemoryCheckpointStore()
        manager = await _fresh(store, "run-d")
        await _agent(
            _Recording([_calls(("weather", {"city": "Rome"})), _answer("ok")])
        ).run("go", checkpoint=manager)

        step = next(
            s for s in manager.checkpoint.steps.values() if s["tool_name"] == "weather"
        )
        assert set(step["result"]) == {"observation", "is_error"}

    async def test_a_record_from_before_reveals_were_kept_still_replays(self) -> None:
        store = InMemoryCheckpointStore()
        checkpoint = Checkpoint(run_id="run-e", query="q")
        await store.save(checkpoint)
        manager = CheckpointManager(store, checkpoint)
        first = _Recording([_calls(("weather", {"city": "Rome"})), _Crash])
        with pytest.raises(_Crash):
            await _agent(first).run("go", checkpoint=manager)

        resumed = _Recording([_answer("ok")])
        result = await _agent(resumed).run(
            "go", checkpoint=await _reload(store, "run-e")
        )

        assert resumed.calls == 1
        assert result.output == "ok"


class TestACaptureBelongsToOneAgent:
    def test_another_agents_reveal_is_not_recorded(self) -> None:
        from baselith.core.agent._reveal import capture_reveals

        mine, other = _agent(_Model([])), _agent(_Model([]))

        with capture_reveals(mine) as seen:
            other.reveal_tools(["stocks"])
            assert seen == []
            mine.reveal_tools(["stocks"])

        assert seen == ["stocks"]

    def test_nothing_is_collected_outside_a_capture(self) -> None:
        from baselith.core.agent._reveal import note_reveal

        note_reveal(object(), ["stocks"])  # no capture bound: a no-op, not an error
