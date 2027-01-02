"""An operator learns why a run failed from ``GET /runs/{run_id}`` alone.

Each case drives a real orchestrator, agent loop and checkpoint with the default
settings, then reads nothing but the HTTP answer.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

import baselith.plugins.api_routers.routes.runs as runs_module
from baselith.core.agent import Agent
from baselith.core.orchestration.budget_context import get_active_budget
from baselith.core.orchestration.checkpoint import InMemoryCheckpointStore
from baselith.core.orchestration.contract import (
    AgentContract,
    Capabilities,
    ContractValidator,
)
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.reasoning.react import ToolDefinition
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.messages import Message, TextBlock, ToolUseBlock
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall
from baselith.plugins.api_routers.routes.admin import verify_credentials

pytestmark = pytest.mark.unit

QUESTION = "what does the SECRET-QUESTION invoice say"
ANSWER = "the SECRET-ANSWER"
LEAK = "SECRET-LEAK"


class _Model:
    """Serves ``turns`` in order; an exception among them is raised."""

    supports_messages = True
    supports_text_streaming = True

    def __init__(self, *turns: Any) -> None:
        self._turns = list(turns)

    async def generate_messages(self, messages: list[Message], **_: Any) -> Any:
        turn = self._turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        budget = get_active_budget()
        assert budget is not None
        budget.charge(0.01)
        budget.record_tokens(100)
        return turn


def _asks(name: str, **arguments: Any) -> LLMResult:
    call = ToolCall(id=f"toolu-{name}", name=name, arguments=arguments)
    block = ToolUseBlock(id=call.id, name=name, input=arguments)
    return LLMResult(
        text="",
        tool_calls=[call],
        stop_reason="tool_use",
        message=Message(role="assistant", content=[block]),
    )


def _says(text: str) -> LLMResult:
    return LLMResult(
        text=text,
        tool_calls=[],
        stop_reason="end_turn",
        message=Message(role="assistant", content=[TextBlock(text=text)]),
    )


def _read(path: str) -> str:
    return f"{LEAK} {path}"


def _broken(path: str) -> str:
    raise RuntimeError(f"cannot open {LEAK}")


class _Handler:
    def __init__(self, model: _Model) -> None:
        self._model = model

    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        agent: Agent[str] = Agent(
            llm_service=self._model,
            tools=[
                ToolDefinition("read", _read, "d", category="read_only"),
                ToolDefinition("wipe", _read, "d", category="mutating"),
                ToolDefinition("broken", _broken, "d", category="read_only"),
            ],
        )
        done = await agent.run(query)
        return {"response": str(done.output)}


async def _explained(
    monkeypatch: pytest.MonkeyPatch, *turns: Any
) -> tuple[dict[str, Any], str]:
    """Run the turns as one request; the run's report, parsed and raw."""
    from fastapi import FastAPI

    store = InMemoryCheckpointStore()
    orchestrator = Orchestrator(
        checkpoint_store=store,
        default_intent="read",
    )
    orchestrator.contract_validator = ContractValidator(
        AgentContract(
            name="reader",
            version="1.0",
            identity="reads",
            capabilities=Capabilities(allowed_tools=["read", "broken"]),
        )
    )
    orchestrator._flow_handlers["read"] = _Handler(_Model(*turns))
    await orchestrator.process(QUESTION, {}, intent="read", run_id="run-1")

    monkeypatch.setattr(runs_module, "get_default_checkpoint_store", lambda: store)
    app = FastAPI()
    app.include_router(runs_module.router)
    app.dependency_overrides[verify_credentials] = lambda: "admin"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://t"
    ) as client:
        answer = await client.get("/runs/run-1")
    assert answer.status_code == 200, answer.text
    return answer.json(), answer.text


def _tools(report: dict[str, Any]) -> list[tuple[str, str, str | None]]:
    return [
        (step["tool"], step["outcome"], step["error_code"])
        for step in report["steps"]
        if step["category"] != "llm"
    ]


async def test_a_refused_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    report, raw = await _explained(
        monkeypatch,
        _asks("wipe", path="/a"),
        _asks("made_up", path="/a"),
        _asks("read", wrong="/a"),
        _asks("read", path="/a"),
        _says(ANSWER),
    )
    assert report["status"] == "completed" and report["error_code"] is None
    assert _tools(report) == [
        ("wipe", "refused", "contract_violation"),
        ("made_up", "refused", "unknown_tool"),
        ("read", "refused", "invalid_arguments"),
        ("read", "success", None),
    ]
    assert report["usage"]["cost_usd"] == pytest.approx(0.05)
    assert report["usage"]["tokens"] == 500
    assert report["ended_at"] >= report["started_at"]
    assert "SECRET" not in raw


async def test_a_failed_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    report, raw = await _explained(
        monkeypatch, _asks("broken", path="/a"), _says(ANSWER)
    )
    assert report["status"] == "completed"
    assert _tools(report) == [("broken", "failure", "tool_failed")]
    (step,) = [s for s in report["steps"] if s["tool"] == "broken"]
    assert step["duration_ms"] >= 0 and step["at"] and step["recorded"] is True
    assert "SECRET" not in raw


async def test_a_provider_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    report, raw = await _explained(
        monkeypatch,
        _asks("read", path="/a"),
        LLMProviderError(f"401 for {QUESTION} with key {LEAK}"),
    )
    assert report["status"] == "failed"
    assert report["error_code"] == "provider_unavailable"
    assert report["error_detail"] == "LLMProviderError"
    last = report["steps"][-1]
    assert (last["category"], last["outcome"], last["error_code"]) == (
        "llm",
        "failure",
        "provider_unavailable",
    )
    assert last["recorded"] is False
    assert _tools(report) == [("read", "success", None)]
    assert report["usage"]["cost_usd"] == pytest.approx(0.01)
    assert report["duration_ms"] >= 0
    assert "SECRET" not in raw
