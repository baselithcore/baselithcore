"""Operator cancel of a streamed run (``process_stream``).

The streamed path registers the task that drives the generator (not the child
task that opens the checkpoint), so a cancel that lands while the handler is
awaiting ends the stream with a notice, recorded as ``failed: cancelled``. A
cancel that lands while the generator is suspended at a ``yield`` reaches the
consumer, not the generator — that one tears the consumer's step, as a client
disconnect does, and is still recorded.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

import pytest

from baselith.core.orchestration.checkpoint import (
    STATUS_FAILED,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.orchestration.run_control import (
    get_run_control,
    reset_run_control,
)
from baselith.core.orchestration.run_events import reset_run_event_stream

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _fresh_singletons():
    reset_run_control()
    reset_run_event_stream()
    yield
    reset_run_control()
    reset_run_event_stream()


class _SlowStream:
    """Yields one chunk, then parks on an await, like a model mid-answer."""

    def __init__(self) -> None:
        self.parked = asyncio.Event()
        self.interrupted = False

    async def handle(self, query: str, context: dict[str, Any]) -> AsyncIterator[str]:
        yield "first "
        self.parked.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.interrupted = True
            raise
        yield "never"


def _orchestrator(monkeypatch, handler: Any, store: Any) -> Orchestrator:
    orch = Orchestrator(checkpoint_store=store)
    orch._stream_handlers["s"] = handler

    async def classify(query: str) -> str:
        return "s"

    monkeypatch.setattr(orch, "classify_intent_async", classify)
    return orch


async def test_operator_cancel_ends_the_stream_with_a_notice(monkeypatch) -> None:
    store = InMemoryCheckpointStore()
    handler = _SlowStream()
    orch = _orchestrator(monkeypatch, handler, store)
    chunks: list[str] = []

    async def consume() -> None:
        async for chunk in orch.process_stream("q", run_id="stream-1"):
            chunks.append(chunk)

    consumer = asyncio.ensure_future(consume())
    await asyncio.wait_for(handler.parked.wait(), timeout=5)
    control = get_run_control()
    assert control.is_local("stream-1")

    assert control.request_cancel("stream-1") == "signalled"
    await asyncio.wait_for(consumer, timeout=5)  # no CancelledError

    assert chunks[-1] == "Run cancelled."
    assert "never" not in "".join(chunks)
    assert handler.interrupted is True
    assert consumer.cancelling() == 0
    checkpoint = await store.load("stream-1")
    assert checkpoint is not None
    assert checkpoint.status == STATUS_FAILED and checkpoint.error == "cancelled"
    assert not control.is_local("stream-1")


async def test_a_streamed_run_is_registered_on_the_driving_task(monkeypatch) -> None:
    store = InMemoryCheckpointStore()
    handler = _SlowStream()
    orch = _orchestrator(monkeypatch, handler, store)

    async def consume() -> None:
        async for _ in orch.process_stream("q", run_id="stream-2"):
            pass

    consumer = asyncio.ensure_future(consume())
    await asyncio.wait_for(handler.parked.wait(), timeout=5)

    # Not the short-lived child task that opened the checkpoint.
    assert get_run_control()._active["stream-2"].task is consumer
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    assert not get_run_control().is_local("stream-2")


async def test_a_cancel_between_chunks_is_a_disconnect_not_a_notice(
    monkeypatch,
) -> None:
    """The generator is suspended at a ``yield`` while the consumer works: the
    cancellation lands in the consumer's own await. That is a plain
    cancellation (not absorbed), and the run is still recorded as cancelled."""
    store = InMemoryCheckpointStore()

    class _Chatty:
        async def handle(
            self, query: str, context: dict[str, Any]
        ) -> AsyncIterator[str]:
            for chunk in ("a", "b", "c"):
                yield chunk

    orch = _orchestrator(monkeypatch, _Chatty(), store)
    consuming = asyncio.Event()

    async def consume() -> None:
        # ``aclosing``: what every stream consumer in the app does, so a client
        # that leaves closes the generator and the run is recorded.
        async with aclosing(orch.process_stream("q", run_id="stream-3")) as stream:
            async for _ in stream:
                consuming.set()
                await asyncio.sleep(30)  # a slow client between chunks

    consumer = asyncio.ensure_future(consume())
    await asyncio.wait_for(consuming.wait(), timeout=5)

    assert get_run_control().request_cancel("stream-3") == "signalled"
    with pytest.raises(asyncio.CancelledError):
        await consumer

    checkpoint = await store.load("stream-3")
    assert checkpoint is not None
    assert checkpoint.status == STATUS_FAILED and checkpoint.error == "cancelled"
    assert not get_run_control().is_local("stream-3")
