"""What the producers publish is what the Python SDK's typed events can read."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from baselith.core.orchestration.autonomy import ApprovalPendingError
from baselith.core.orchestration.checkpoint import InMemoryCheckpointStore
from baselith.core.orchestration.run_events import (
    TERMINAL_EVENT_TYPES,
    reset_run_event_stream,
    stream_run_events,
)
from baselith.core.orchestration.run_inbox import RunInbox, new_entry

pytestmark = [pytest.mark.contract]

#: Correlation keys every payload may carry; they are read from ``data``.
_COMMON = {"run_id", "replayed_from_checkpoint"}


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> Any:
    root = Path(__file__).parents[4] / "sdk" / "python"
    monkeypatch.syspath_prepend(str(root))
    loaded = "baselith_sdk" in sys.modules
    import baselith_sdk.run_events as module

    yield module
    if not loaded:
        for name in [n for n in sys.modules if n.split(".")[0] == "baselith_sdk"]:
            del sys.modules[name]


class _Tool:
    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        async def step() -> str:
            return "out"

        await context["checkpoint"].run_step("toolA", {"q": query}, step)
        return {"response": "done"}


class _Told:
    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        await context["checkpoint"].add_user_message(new_entry("m1", "x"))
        RunInbox(context["checkpoint"]).take()
        return {"response": "done"}


class _Boom:
    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("boom")


class _Gated:
    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        raise ApprovalPendingError("toolA", "destructive", "run")


async def _events(handler: Any) -> list[Any]:
    from baselith.core.orchestration.orchestrator import Orchestrator

    reset_run_event_stream()
    orch = Orchestrator(
        checkpoint_store=InMemoryCheckpointStore(), default_intent="test_intent"
    )
    orch.classify_intent_async = AsyncMock(return_value="test_intent")
    orch._flow_handlers["test_intent"] = handler
    return [event async for event in stream_run_events(orch, "hello", run_id="run")]


async def test_every_published_key_has_a_property_with_its_value(sdk) -> None:
    seen: set[str] = set()
    for handler in (_Tool(), _Told(), _Boom(), _Gated()):
        for event in await _events(handler):
            wire = event.model_dump(mode="json")
            typed = sdk.typed_run_event(wire)
            assert type(typed).__name__ != "RunEvent", wire["type"]
            for key in set(wire["data"]) - _COMMON:
                assert getattr(typed, key) == wire["data"][key], (wire["type"], key)
            assert typed.is_terminal is (event.type in TERMINAL_EVENT_TYPES)
            seen.add(wire["type"])
    assert seen == {
        "run_started",
        "tool_call",
        "tool_result",
        "user_message",
        "final",
        "error",
        "human",
    }
