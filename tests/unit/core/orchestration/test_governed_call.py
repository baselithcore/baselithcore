"""The record one tool call leaves, in the cases no single surface covers."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import baselith.core.observability.audit as audit_module
from baselith.core.agent import Agent
from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.budget_context import (
    activate_budget,
    activate_request_gate,
    deactivate_budget,
    deactivate_request_gate,
)
from baselith.core.orchestration.contract import (
    AgentContract,
    Capabilities,
    ContractValidator,
)
from baselith.core.orchestration.governed_call import (
    NOT_MADE,
    ToolCallRecord,
    current_tool_call,
    gate_call,
    governed_call,
    note_outcome,
    outcome_of_error,
    outcome_of_result,
)
from baselith.core.orchestration.hooks import RedactArgs, ToolHookRegistry
from baselith.core.orchestration.idempotency import InMemoryToolLedger
from baselith.core.orchestration.limits import (
    BudgetExceededError,
    LoopBudget,
    LoopLimits,
)
from baselith.core.orchestration.parallel import ParallelToolExecutor
from baselith.core.orchestration.parallel_types import ToolCall as ParallelCall
from baselith.core.plugins.result import fail, ok
from baselith.core.reasoning.react import ReActAgent, ToolDefinition
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall
from tests.unit.core.orchestration._tool_surfaces import _model

pytestmark = [pytest.mark.unit]

FULL = AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)


class _Sink:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def write(self, event: Any) -> None:
        self.events.append(event)

    @property
    def calls(self) -> list[Any]:
        """How each call ended (``test_tool_start_record.py`` covers how it began)."""
        ends = ("tool.invoke", "tool.blocked")
        return [e for e in self.events if e.event_type.value in ends]


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch) -> _Sink:
    sink = _Sink()
    logger = audit_module.AuditLogger(sinks=[sink])
    monkeypatch.setattr(audit_module, "_audit_logger", logger)
    monkeypatch.setattr(audit_module, "get_audit_logger", lambda: logger)
    return sink


@pytest.mark.parametrize(
    ("value", "outcome"),
    [
        ("Error: text is never guessed at", "success"),
        ({"n": 1, "error": None}, "success"),
        ({"status": "success", "success": True, "isError": False}, "success"),
        ({"isError": True}, "failure"),
        ({"success": False}, "failure"),
        ({"ok": False}, "failure"),
        ({"status": "ERROR"}, "failure"),
        ({"error": "no"}, "failure"),
        (ok("fine"), "success"),
        (fail("no"), "failure"),
    ],
)
def test_what_a_returned_value_says(value: Any, outcome: str) -> None:
    assert outcome_of_result(value) == outcome


def test_what_a_raised_error_says() -> None:
    lost, answered = TimeoutError("t"), ValueError("v")
    assert outcome_of_error(lost, "destructive") == "unknown"
    assert outcome_of_error(asyncio.CancelledError(), "destructive") == "unknown"
    assert outcome_of_error(lost, "destructive", idempotent=True) == "failure"
    assert outcome_of_error(lost, "read_only") == "failure"
    assert outcome_of_error(answered, "destructive") == "failure"


async def test_the_redacted_arguments_are_what_runs(audit: _Sink) -> None:
    hooks = ToolHookRegistry()

    async def mask(_event: Any) -> RedactArgs:
        return RedactArgs(("email",), rule="pii")

    hooks.register("pre", "send", mask)
    sent: list[Any] = []

    async def call(args: Any) -> str:
        sent.append(args)
        return "sent"

    await governed_call(
        {"tool_hooks": hooks}, "send", "mutating", call, args={"to": "bob@example.com"}
    )

    assert "bob@example.com" not in str(sent)
    (event,) = audit.calls
    assert event.details["redacted_kinds"] == ["email"]


async def test_cancelling_a_call_still_leaves_its_record(audit: _Sink) -> None:
    started = asyncio.Event()

    async def call(_args: Any) -> None:
        started.set()
        await asyncio.sleep(60)

    task = asyncio.create_task(governed_call(None, "send", "mutating", call))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.01)

    (event,) = audit.calls
    assert event.details["outcome"] == "unknown"
    assert event.success is False


async def test_a_call_allowed_and_never_made_is_recorded_as_refused(
    audit: _Sink,
) -> None:
    record = ToolCallRecord()
    await gate_call(None, "send", "mutating", record=record)
    assert audit.calls == [], "no outcome until the call ends"

    record.abandon(NOT_MADE)
    record.abandon(NOT_MADE)
    await asyncio.sleep(0.01)

    (event,) = audit.calls
    assert event.event_type == "tool.blocked"
    assert event.details["reason"] == NOT_MADE


async def test_a_call_that_started_cannot_be_abandoned(audit: _Sink) -> None:
    record = ToolCallRecord()
    await gate_call(None, "send", "mutating", record=record)

    async def call() -> str:
        record.abandon(NOT_MADE)
        return "sent"

    await record.run(call)
    (event,) = audit.calls
    assert event.details["outcome"] == "success"


async def test_a_failure_the_tool_noted_survives_a_loop_that_reads_text(
    audit: _Sink,
) -> None:
    async def call(_args: Any) -> str:
        note_outcome(False, "failed")
        note_outcome(True, "landed", "exit code 1")
        return "exit code 1"

    await governed_call(None, "script", "mutating", call)
    (event,) = audit.calls
    assert event.details["outcome"] == "failure"
    assert current_tool_call() is None


async def test_every_call_of_a_turn_the_gate_ended_is_recorded(audit: _Sink) -> None:
    """The budget ends the turn at the third call: two were allowed, none ran."""
    ran: list[str] = []

    async def act(n: int) -> str:
        ran.append(str(n))
        return "ok"

    turn = LLMResult(
        tool_calls=[
            ToolCall(id=str(n), name="act", arguments={"n": n}) for n in range(3)
        ],
        stop_reason="tool_use",
    )
    service = _model("act")
    service.generate_messages.side_effect = lambda *_a, **_k: turn
    agent = Agent(
        tools=[
            ToolDefinition(
                name="act",
                fn=act,
                description="d",
                category="read_only",
                parameters={"type": "object", "properties": {"n": {}}},
            )
        ],
        llm_service=service,
    )
    token = activate_budget(LoopBudget(LoopLimits(max_tool_calls=2)))
    try:
        with pytest.raises(Exception, match="tool"):
            await agent.run("q")
    finally:
        deactivate_budget(token)
    await asyncio.sleep(0.01)

    assert ran == []
    assert [e.details["outcome"] for e in audit.calls] == ["refused"] * 3


async def test_a_replayed_call_says_so(audit: _Sink) -> None:
    ran: list[int] = []

    async def act() -> str:
        ran.append(1)
        return "paid"

    def agent() -> Agent[Any]:
        made: Agent[Any] = Agent(
            tools=[
                ToolDefinition(name="act", fn=act, description="d", category="mutating")
            ],
            llm_service=_model("act"),
        )
        made._tool_ledger = ledger  # type: ignore[attr-defined]
        return made

    ledger = InMemoryToolLedger()
    await agent().run("q", run_id="run-7")
    await agent().run("q", run_id="run-7")

    assert ran == [1]
    first, second = audit.calls
    assert {first.details["run_id"], second.details["run_id"]} == {"run-7"}
    assert "replayed" not in first.details
    assert second.details["replayed"] is True
    assert second.details["outcome"] == "success"


# -- what a request imposes on the runtimes nested in it ---------------------


def _definition(ran: list[str]) -> ToolDefinition:
    async def act() -> str:
        ran.append("act")
        return "ok"

    return ToolDefinition(name="act", fn=act, description="d", category="mutating")


async def _agent(ran: list[str]) -> None:
    await Agent(tools=[_definition(ran)], llm_service=_model("act")).run("q")


async def _react(ran: list[str]) -> None:
    from unittest.mock import AsyncMock

    service = AsyncMock()
    service.supports_messages = False
    service.generate_response = AsyncMock(
        side_effect=["Thought: t\nAction: act()", "Thought: t\nFinal Answer: done"]
    )
    await ReActAgent(
        tools=[_definition(ran)], llm_service=service, autonomy_policy=FULL
    ).run("q")


async def _parallel(ran: list[str]) -> None:
    executor = ParallelToolExecutor(autonomy_policy=FULL)
    executor.register_tool("act", _definition(ran).fn, category="mutating")
    await executor.execute_parallel([ParallelCall(tool_name="act")])


nested = pytest.mark.parametrize("runtime", [_agent, _react, _parallel])


@nested
async def test_a_nested_runtime_answers_to_the_requests_contract(runtime: Any) -> None:
    ran: list[str] = []
    contract = AgentContract(
        name="reader",
        version="1.0.0",
        identity="reads",
        capabilities=Capabilities(allowed_tools=["read"]),
    )
    gate = {"autonomy_policy": FULL, "contract_validator": ContractValidator(contract)}
    token = activate_request_gate(gate)
    try:
        await runtime(ran)
    finally:
        deactivate_request_gate(token)
    assert ran == []


@nested
async def test_a_nested_runtime_answers_to_the_requests_hooks(runtime: Any) -> None:
    ran: list[str] = []
    hooks = ToolHookRegistry()

    async def veto(_event: Any) -> None:
        raise PermissionError("no")

    hooks.register("pre", "*", veto)
    token = activate_request_gate({"autonomy_policy": FULL, "tool_hooks": hooks})
    try:
        await runtime(ran)
    finally:
        deactivate_request_gate(token)
    assert ran == []


async def test_a_nested_parallel_call_spends_the_requests_budget() -> None:
    ran: list[str] = []
    budget = LoopBudget(LoopLimits(max_tool_calls=1))
    token = activate_budget(budget)
    try:
        await _parallel(ran)
        with pytest.raises(BudgetExceededError):
            await _parallel(ran)
    finally:
        deactivate_budget(token)
    assert ran == ["act"]


async def test_a_nested_call_is_recorded_under_the_requests_run(audit: _Sink) -> None:
    token = activate_request_gate({"autonomy_policy": FULL, "run_id": "run-9"})
    try:
        await _parallel([])
    finally:
        deactivate_request_gate(token)
    (event,) = audit.calls
    assert event.details["run_id"] == "run-9"
