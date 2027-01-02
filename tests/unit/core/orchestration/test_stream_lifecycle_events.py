"""A streamed run announces itself as a processed one does.

``process()`` published ``run_started`` and a terminal event; ``process_stream``
published neither, so whoever attached to a chat answer being streamed waited on
keepalives after it had ended.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from baselith.core.orchestration.autonomy import ApprovalPendingError
from baselith.core.orchestration.checkpoint import InMemoryCheckpointStore
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.orchestration.run_events import (
    get_run_event_stream,
    reset_run_event_stream,
)

pytestmark = [pytest.mark.unit]


class _Handler:
    def __init__(self, failure: Exception | None) -> None:
        self.failure = failure

    async def handle(self, query: str, context: dict[str, Any]) -> AsyncIterator[str]:
        yield "mail me at leak@example.com, "
        if self.failure is not None:
            raise self.failure
        yield "bye"


async def _run(monkeypatch, failure: Exception | None) -> list[Any]:
    reset_run_event_stream()
    orchestrator = Orchestrator(checkpoint_store=InMemoryCheckpointStore())
    orchestrator._stream_handlers["s"] = _Handler(failure)

    async def classify(query: str) -> str:
        return "s"

    monkeypatch.setattr(orchestrator, "classify_intent_async", classify)
    subscription = get_run_event_stream().subscribe("r")
    delivered = [c async for c in orchestrator.process_stream("q", run_id="r")]
    events = []
    while not subscription._queue.empty():
        events.append(subscription._queue.get_nowait())
    subscription.close()
    reset_run_event_stream()
    return [delivered, *events]


async def test_a_completed_stream_ends_on_the_answer_it_delivered(monkeypatch) -> None:
    delivered, started, final = await _run(monkeypatch, None)
    assert (started.type.value, started.data["intent"]) == ("run_started", "s")
    assert final.type.value == "final"
    assert final.data["response"] == "".join(delivered)
    assert "leak@example.com" not in final.data["response"]


async def test_a_failed_stream_ends_on_an_error(monkeypatch) -> None:
    _, _, error = await _run(monkeypatch, ValueError("boom"))
    assert (error.type.value, error.data["error"]) == (
        "error",
        "run_failed: ValueError",
    )


async def test_a_paused_stream_ends_on_the_request(monkeypatch) -> None:
    pause = ApprovalPendingError("wire_money", "destructive", "r")
    _, _, human = await _run(monkeypatch, pause)
    assert human.type.value == "human"
    assert human.data["tool_name"] == "wire_money"
    assert human.data["category"] == "destructive"
