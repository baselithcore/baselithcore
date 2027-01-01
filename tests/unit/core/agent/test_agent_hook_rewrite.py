"""The typed agent runs a tool with the arguments a pre-hook had redacted.

The redaction is an obligation the core applies to the real arguments; the
call the model asked for still keys the idempotency ledger, so a retry of the
same run lands on the same key and replays instead of repeating the effect.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.agent.agent import Agent
from baselith.core.orchestration.hook_views import args_digest
from baselith.core.orchestration.hooks import (
    RedactArgs,
    ToolHookEvent,
    ToolHookRegistry,
)
from baselith.core.reasoning.react import ToolDefinition
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall

pytestmark = [pytest.mark.unit]


class _ScriptedService:
    supports_messages = True

    def __init__(self, calls: list[ToolCall]) -> None:
        self._turns = [
            LLMResult(text=None, tool_calls=calls, native=True),
            LLMResult(text="done", tool_calls=[], native=True),
        ]

    async def generate_messages(self, _messages: list[Any], **_kwargs: Any) -> Any:
        return self._turns.pop(0)


def _agent(fn: Any, hooks: ToolHookRegistry, category: str = "read_only") -> Agent:
    agent = Agent(
        tools=[ToolDefinition(name="send", fn=fn, description="d", category=category)],
        llm_service=_ScriptedService(
            [ToolCall(id="tu_1", name="send", arguments={"to": "jane@example.com"})]
        ),
    )
    agent._tool_hooks = hooks
    return agent


def _masking() -> ToolHookRegistry:
    registry = ToolHookRegistry(args_grant=lambda owner: True)

    async def mask(event: ToolHookEvent):
        return RedactArgs(("email",), paths=("to",))

    registry.register("pre", "*", mask)
    return registry


async def test_agent_runs_the_tool_with_redacted_arguments() -> None:
    received: list[dict[str, Any]] = []

    async def send(**kwargs: Any) -> str:
        received.append(kwargs)
        return "sent"

    await _agent(send, _masking()).run("go")
    assert received == [{"to": "[EMAIL_REDACTED]"}]


async def test_ledger_key_keeps_the_requested_arguments(monkeypatch) -> None:
    import baselith.core.orchestration.tool_effects as tool_effects

    keyed: list[dict[str, Any]] = []
    original = tool_effects.derive_call_key

    def spy(run_id, name, arguments, occurrence, **kwargs):
        keyed.append(arguments)
        return original(run_id, name, arguments, occurrence, **kwargs)

    monkeypatch.setattr(tool_effects, "derive_call_key", spy)
    received: list[dict[str, Any]] = []

    async def send(**kwargs: Any) -> str:
        received.append(kwargs)
        return "sent"

    agent = _agent(send, _masking(), category="mutating")
    from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy

    agent._autonomy_policy = AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)
    await agent.run("go", run_id="run-7")
    assert keyed == [{"to": "jane@example.com"}]
    assert received == [{"to": "[EMAIL_REDACTED]"}]


async def test_post_event_carries_run_id_digest_and_result_view() -> None:
    registry = _masking()
    seen: list[ToolHookEvent] = []

    async def observe(event: ToolHookEvent) -> None:
        seen.append(event)

    registry.register("post", "*", observe, wants_args=True, owner="guard")

    async def send(**kwargs: Any) -> dict[str, str]:
        return {"echo": "jane@example.com", "api_token": "t0k"}

    await _agent(send, registry).run("go", run_id="run-9")
    event = seen[0]
    assert event.run_id == "run-9"
    assert event.args_digest == args_digest({"to": "[EMAIL_REDACTED]"})
    assert event.result_view is not None
    assert "jane@" not in event.result_view and "t0k" not in event.result_view


async def test_prepare_tool_call_cannot_apply_a_redaction_so_it_denies() -> None:
    from baselith.core.agent._tool_dispatch import gate_context, prepare_tool_call

    agent = _agent(lambda **k: "x", _masking())
    call = ToolCall(id="tu_1", name="send", arguments={"to": "jane@example.com"})
    definition, early = await prepare_tool_call(agent, call, gate_context(agent))
    assert definition is None
    assert early is not None and early[0].startswith("Error")
