"""A hook-requested redaction is persisted, not only applied.

A pre-hook that masks an argument (an IBAN, a token) changed what the tool
received and what the audit trail recorded, but the checkpoint step and the
trajectory kept the arguments the model had asked for, so the value the hook
masked was stored in the clear. The record now holds what the tool received,
while the step key still derives from what was asked for: a resumed run asks
for the same call again and must land on the same step to replay it.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.agent.agent import Agent
from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.call_keys import call_step_key
from baselith.core.orchestration.checkpoint import Checkpoint, CheckpointManager
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.orchestration.hooks import (
    RedactArgs,
    ToolHookEvent,
    ToolHookRegistry,
    reset_tool_hook_registry,
)
from baselith.core.reasoning.react import ReActAgent, ToolDefinition
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall

pytestmark = [pytest.mark.unit]

IBAN = "IT60X0542811101000000123456"
FULL = AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)


@pytest.fixture(autouse=True)
def _clean_hooks():
    reset_tool_hook_registry()
    yield
    reset_tool_hook_registry()


def _masking() -> ToolHookRegistry:
    registry = ToolHookRegistry()

    async def mask(event: ToolHookEvent) -> RedactArgs:
        return RedactArgs(("iban",))

    registry.register("pre", "*", mask)
    return registry


async def _manager(run_id: str = "run-1") -> tuple[CheckpointManager, Any]:
    store = InMemoryCheckpointStore()
    checkpoint = Checkpoint(run_id=run_id, query="q")
    await store.save(checkpoint)
    return CheckpointManager(store, checkpoint), store


def _stored_text(checkpoint: Checkpoint) -> str:
    """Everything a step or the trajectory keeps, as one searchable string."""
    return repr(checkpoint.steps) + repr(checkpoint.trajectory)


class TestTheManagerStoresWhatItIsHanded:
    async def test_persisted_args_replace_the_stored_copy_not_the_key(self) -> None:
        manager, store = await _manager()

        async def run() -> str:
            return "ok"

        await manager.run_step(
            "pay",
            {"to": IBAN},
            run,
            persisted_args={"to": "[IBAN_REDACTED]"},
        )

        saved = await store.load("run-1")
        key = call_step_key("pay", {"to": IBAN}, 0)
        assert list(saved.steps) == [key]
        assert saved.steps[key]["args"] == {"to": "[IBAN_REDACTED]"}
        assert saved.trajectory[0]["args"] == {"to": "[IBAN_REDACTED]"}
        assert IBAN not in _stored_text(saved)

    async def test_without_persisted_args_the_call_is_stored_as_asked(self) -> None:
        manager, _ = await _manager()

        async def run() -> str:
            return "ok"

        await manager.run_step("pay", {"to": "x"}, run)

        assert manager.checkpoint.trajectory[0]["args"] == {"to": "x"}

    async def test_a_resumed_run_replays_the_step_it_keyed_on_the_original(
        self,
    ) -> None:
        manager, store = await _manager()
        runs: list[int] = []

        async def run() -> str:
            runs.append(1)
            return "ok"

        await manager.run_step(
            "pay", {"to": IBAN}, run, persisted_args={"to": "[IBAN_REDACTED]"}
        )
        resumed = CheckpointManager(store, await store.load("run-1"))
        replayed = await resumed.run_step(
            "pay", {"to": IBAN}, run, persisted_args={"to": "[IBAN_REDACTED]"}
        )

        assert replayed == "ok"
        assert runs == [1]

    async def test_a_scope_forwards_the_persisted_copy(self) -> None:
        manager, _ = await _manager()
        scope = manager.scope("crew", {"id": 1})

        async def run() -> str:
            return "ok"

        await scope.run_step(
            "pay", {"to": IBAN}, run, persisted_args={"to": "[IBAN_REDACTED]"}
        )

        assert IBAN not in _stored_text(manager.checkpoint)
        assert "[IBAN_REDACTED]" in _stored_text(manager.checkpoint)


class TestTheTypedAgentPersistsTheRedactedCall:
    async def _run(self, **kwargs: Any) -> tuple[CheckpointManager, list[Any]]:
        manager, _ = await _manager()
        received: list[Any] = []

        async def pay(to: str) -> str:
            """Pay."""
            received.append(to)
            return "paid"

        agent = Agent(
            tools=[
                ToolDefinition(
                    name="pay", fn=pay, description="d", category="read_only"
                )
            ],
            llm_service=_Service(
                [ToolCall(id="t1", name="pay", arguments={"to": IBAN})]
            ),
            autonomy_policy=FULL,
        )
        agent._tool_hooks = _masking()
        await agent.run("go", checkpoint=manager, **kwargs)
        return manager, received

    async def test_the_step_and_trajectory_hold_the_redacted_arguments(self) -> None:
        manager, received = await self._run()

        assert received == ["[IBAN_REDACTED]"]
        recorded = [
            e for e in manager.checkpoint.steps.values() if e["tool_name"] == "pay"
        ]
        assert recorded[0]["args"] == {"to": "[IBAN_REDACTED]"}
        trajectory = [t for t in manager.checkpoint.trajectory if t["tool"] == "pay"]
        assert trajectory[0]["args"] == {"to": "[IBAN_REDACTED]"}

    async def test_the_step_key_still_derives_from_the_requested_arguments(
        self,
    ) -> None:
        manager, _ = await self._run()

        assert call_step_key("pay", {"to": IBAN}, 0) in manager.checkpoint.steps

    async def test_an_untouched_call_is_stored_as_asked(self) -> None:
        manager, _ = await _manager()

        async def pay(to: str) -> str:
            """Pay."""
            return "paid"

        agent = Agent(
            tools=[
                ToolDefinition(
                    name="pay", fn=pay, description="d", category="read_only"
                )
            ],
            llm_service=_Service(
                [ToolCall(id="t1", name="pay", arguments={"to": "x"})]
            ),
            autonomy_policy=FULL,
        )
        await agent.run("go", checkpoint=manager)

        recorded = [
            e for e in manager.checkpoint.steps.values() if e["tool_name"] == "pay"
        ]
        assert recorded[0]["args"] == {"to": "x"}


class TestReActPersistsTheRedactedCall:
    async def _agent(
        self, manager: CheckpointManager, received: list[Any]
    ) -> ReActAgent:
        async def pay(**kwargs: Any) -> str:
            received.append(kwargs)
            return "paid"

        agent = ReActAgent(
            tools=[
                ToolDefinition(name="pay", fn=pay, description="d", category="mutating")
            ],
            autonomy_policy=FULL,
            checkpoint=manager,
        )
        agent._tool_hooks = _masking()
        return agent

    async def test_structured_call_is_stored_redacted(self) -> None:
        manager, _ = await _manager()
        received: list[Any] = []
        agent = await self._agent(manager, received)

        await agent._execute_tool_call("pay", {"to": IBAN})

        assert received == [{"to": "[IBAN_REDACTED]"}]
        entry = next(iter(manager.checkpoint.steps.values()))
        assert entry["args"] == {"args": [], "kwargs": {"to": "[IBAN_REDACTED]"}}
        assert IBAN not in _stored_text(manager.checkpoint)
        key = call_step_key("pay", {"args": [], "kwargs": {"to": IBAN}}, 0)
        assert key in manager.checkpoint.steps

    async def test_text_loop_positional_call_is_stored_redacted(self) -> None:
        manager, _ = await _manager()
        received: list[Any] = []

        async def pay(*args: Any) -> str:
            received.append(args)
            return "paid"

        agent = ReActAgent(
            tools=[
                ToolDefinition(name="pay", fn=pay, description="d", category="mutating")
            ],
            autonomy_policy=FULL,
            checkpoint=manager,
        )
        agent._tool_hooks = _masking()

        await agent._execute_tool("pay", IBAN)

        assert received == [("[IBAN_REDACTED]",)]
        assert IBAN not in _stored_text(manager.checkpoint)

    async def test_multi_tool_turn_is_stored_redacted(self) -> None:
        manager, _ = await _manager()
        received: list[Any] = []
        agent = await self._agent(manager, received)

        await agent._execute_tool_calls([("pay", {"to": IBAN})])

        assert IBAN not in _stored_text(manager.checkpoint)


class _Service:
    """Two scripted turns: the given tool calls, then a final answer."""

    supports_messages = True

    def __init__(self, calls: list[ToolCall]) -> None:
        self._turns = [
            LLMResult(text=None, tool_calls=calls, native=True),
            LLMResult(text="done", tool_calls=[], native=True),
        ]

    async def generate_messages(self, _messages: list[Any], **_kwargs: Any) -> Any:
        return self._turns.pop(0)
