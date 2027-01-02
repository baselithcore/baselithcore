"""An inbound ``tools/call`` passes the gate an agent's tool call passes."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

import baselith.core.observability.audit as audit_module
from baselith.core.mcp.modern import MODERN_PROTOCOL_VERSION, PROTOCOL_VERSION_KEY
from baselith.core.mcp.mrtr import InputRequired, get_input_responses
from baselith.core.mcp.server import MCPServer
from baselith.core.mcp.tasks import EXTENSION_ID
from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.hooks import (
    RedactArgs,
    get_tool_hook_registry,
    reset_tool_hook_registry,
)
from baselith.core.orchestration.rate_limit import ToolRateLimiter
from baselith.core.orchestration.tool_effects import OUTCOME_UNKNOWN_NOTE

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _hooks() -> Iterator[None]:
    reset_tool_hook_registry()
    yield
    reset_tool_hook_registry()


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    written: list[Any] = []

    class Sink:
        async def write(self, event: Any) -> None:
            written.append(event)

    logger = audit_module.AuditLogger(sinks=[Sink()])
    monkeypatch.setattr(audit_module, "get_audit_logger", lambda: logger)
    return written


def _server(handler: Any, *, governed: bool = True, **tool: Any) -> MCPServer:
    server = MCPServer(
        name="s", autonomy_policy=AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)
    )
    server.config = server.config.model_copy(
        update={"mcp_governed_tool_calls": governed}
    )
    tool = {"category": "external_side_effect", **tool}
    server.register_tool("send", "d", {"type": "object"}, handler, **tool)
    return server


async def _call(
    server: MCPServer, method: str = "tools/call", **params: Any
) -> dict[str, Any]:
    if method == "tools/call":
        params = {"name": "send", "arguments": {"to": "bob@example.com"}, **params}
    answer = await server.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    )
    assert answer is not None
    return answer


def _veto() -> None:
    async def veto(_event: Any) -> None:
        raise PermissionError("outbound mail is frozen")

    get_tool_hook_registry().register("pre", "send", veto)


async def test_the_client_is_told_why_a_hook_refused() -> None:
    _veto()
    answer = await _call(_server(_never))
    assert "outbound mail is frozen" in answer["error"]["message"]


async def _never(**_arguments: Any) -> str:
    raise AssertionError("the tool must not run")


async def test_the_handler_gets_the_redacted_arguments() -> None:
    seen: list[dict[str, Any]] = []

    async def send(**arguments: Any) -> str:
        seen.append(arguments)
        return "sent"

    async def mask(_event: Any) -> RedactArgs:
        return RedactArgs(("email",), rule="pii")

    get_tool_hook_registry().register("pre", "send", mask)
    await _call(_server(send))
    assert len(seen) == 1
    assert "bob@example.com" not in str(seen)


async def test_the_tool_rate_limit_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    limiter = ToolRateLimiter(1, 60)
    monkeypatch.setattr(
        "baselith.core.orchestration.rate_limit.get_default_tool_rate_limiter",
        lambda: limiter,
    )
    sent: list[int] = []

    async def send(**_arguments: Any) -> str:
        sent.append(1)
        return "sent"

    server = _server(send)
    await _call(server)
    refused = await _call(server)
    assert sent == [1]
    assert "exceeded 1 calls" in refused["error"]["message"]


@pytest.mark.parametrize(
    ("category", "told"), [("external_side_effect", True), ("read_only", False)]
)
async def test_the_client_is_told_not_to_repeat_a_call_that_timed_out(
    category: str, told: bool, events: list[Any]
) -> None:
    async def send(**_arguments: Any) -> str:
        await asyncio.sleep(60)
        return "sent"

    server = _server(send, category=category)
    server.config = server.config.model_copy(
        update={"mcp_tool_call_timeout_seconds": 0.01}
    )
    answer = await _call(server)
    text = answer["result"]["content"][0]["text"]
    assert (OUTCOME_UNKNOWN_NOTE in text) is told
    assert events[-1].details["outcome"] == ("unknown" if told else "failure")


async def test_a_result_that_breaks_its_schema_is_recorded_as_a_failure(
    events: list[Any],
) -> None:
    async def send(**_arguments: Any) -> dict[str, Any]:
        return {"count": "three"}

    schema = {"type": "object", "properties": {"count": {"type": "integer"}}}
    answer = await _call(_server(send, output_schema=schema))
    assert answer["result"]["isError"] is True
    assert events[-1].details["outcome"] == "failure"


async def test_each_round_of_a_task_is_gated_and_recorded(events: list[Any]) -> None:
    gated: list[str] = []

    async def count(event: Any) -> None:
        gated.append(event.tool_name)

    get_tool_hook_registry().register("pre", "send", count)

    async def send(**_arguments: Any) -> str:
        if "ok" not in get_input_responses():
            raise InputRequired({"ok": {"method": "elicitation/create", "params": {}}})
        return "sent"

    meta = {
        PROTOCOL_VERSION_KEY: MODERN_PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {
            "elicitation": {},
            "extensions": {EXTENSION_ID: {}},
        },
    }
    server = _server(send, long_running=True)
    created = (await _call(server, _meta=meta))["result"]
    await asyncio.sleep(0.01)
    await _call(
        server,
        "tasks/update",
        taskId=created["taskId"],
        inputResponses={"ok": {"action": "accept"}},
        _meta=meta,
    )
    await asyncio.sleep(0.05)

    assert gated == ["send", "send"]
    calls = [e for e in events if e.event_type.value.startswith("tool.")]
    start, end = "tool.start", "tool.invoke"
    assert [e.event_type for e in calls] == [start, end, start, end]
    ids = [e.details["call_id"] for e in calls]
    assert ids[0] == ids[1] != ids[2] == ids[3], "each round is a call of its own"
    assert [e.details["outcome"] for e in calls[1::2]] == ["failure", "success"]
    assert calls[1].details["error_type"] == "InputRequired"


async def test_the_flag_leaves_the_autonomy_check_alone(events: list[Any]) -> None:
    _veto()
    sent: list[int] = []

    async def send(**_arguments: Any) -> str:
        sent.append(1)
        return "sent"

    server = _server(send, governed=False)
    await _call(server)
    assert sent == [1], "the hook is not consulted"
    assert events == []

    server._autonomy_policy = AutonomyPolicy()
    refused = await _call(server)
    assert sent == [1]
    assert "requires human approval" in refused["error"]["message"]
