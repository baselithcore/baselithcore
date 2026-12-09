"""One reader task per stream, not one task per chunk.

``HeartbeatSource`` used to create a task for every read and wait on it: ~37 µs
of scheduling per chunk of a response that is mostly chunks. A single task now
pumps the source into a one-slot queue. What must not change: no item is lost to
a quiet period, the pending read is never cancelled by one, every step runs in
the one copied context, exhaustion and failure surface in order, and closing
the stream (disconnect, deadline, error) cancels the read and then closes the
source.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from baselith.plugins.api_routers.routes._sse import HEARTBEAT, HeartbeatSource
from baselith.plugins.api_routers.routes.chat import sse_stream


async def _numbers(n: int) -> AsyncIterator[int]:
    for i in range(n):
        yield i


async def test_items_arrive_in_order_then_the_stream_ends() -> None:
    reader = HeartbeatSource(_numbers(5), interval=5.0)

    got = [await reader.next() for _ in range(5)]

    assert got == [0, 1, 2, 3, 4]
    with pytest.raises(StopAsyncIteration):
        await reader.next()
    with pytest.raises(StopAsyncIteration):  # and stays ended
        await reader.next()
    await reader.aclose()


async def test_a_long_stream_costs_one_reader_task() -> None:
    loop = asyncio.get_running_loop()
    created: list[Any] = []
    factory = loop.get_task_factory()

    def counting(loop_: asyncio.AbstractEventLoop, coro: Any, **kw: Any) -> Any:
        created.append(coro)
        if factory is not None:
            return factory(loop_, coro, **kw)
        return asyncio.Task(coro, loop=loop_, **kw)

    loop.set_task_factory(counting)
    try:
        reader = HeartbeatSource(_numbers(300), interval=5.0)
        for _ in range(300):
            await reader.next()
        await reader.aclose()
    finally:
        loop.set_task_factory(factory)

    # The pump, and the one that closes the source: not 300 reads.
    assert len(created) <= 3


async def test_a_quiet_interval_yields_a_heartbeat_and_loses_nothing() -> None:
    release = asyncio.Event()

    async def source() -> AsyncIterator[str]:
        await release.wait()
        yield "late"
        yield "later"

    reader = HeartbeatSource(source(), interval=0.01)
    assert await reader.next() is HEARTBEAT
    assert await reader.next() is HEARTBEAT
    release.set()
    assert await reader.next() == "late"
    assert await reader.next() == "later"
    await reader.aclose()


async def test_a_quiet_period_does_not_cancel_the_step_in_progress() -> None:
    steps: list[str] = []

    async def source() -> AsyncIterator[str]:
        try:
            await asyncio.sleep(0.05)  # a slow step spanning several heartbeats
            steps.append("finished")
            yield "item"
        except asyncio.CancelledError:
            steps.append("cancelled")
            raise

    reader = HeartbeatSource(source(), interval=0.005)
    beats = 0
    item = None
    while item is None:
        got = await reader.next()
        if got is HEARTBEAT:
            beats += 1
        else:
            item = got
    await reader.aclose()

    assert item == "item"
    assert beats >= 2
    assert steps == ["finished"]


async def test_a_tighter_timeout_than_the_interval_wins() -> None:
    async def source() -> AsyncIterator[str]:
        await asyncio.sleep(10)
        yield "never"

    reader = HeartbeatSource(source(), interval=60.0)
    assert await reader.next(timeout=0.01) is HEARTBEAT
    assert await reader.next(timeout=0.0) is HEARTBEAT
    await reader.aclose()


async def test_a_failure_arrives_after_the_items_before_it() -> None:
    async def source() -> AsyncIterator[str]:
        yield "a"
        yield "b"
        raise RuntimeError("provider down")

    reader = HeartbeatSource(source(), interval=5.0)

    assert await reader.next() == "a"
    assert await reader.next() == "b"
    with pytest.raises(RuntimeError, match="provider down"):
        await reader.next()
    with pytest.raises(StopAsyncIteration):  # then it is over
        await reader.next()
    await reader.aclose()


async def test_close_cancels_the_read_in_progress_then_closes_the_source() -> None:
    order: list[str] = []

    async def source() -> AsyncIterator[str]:
        try:
            yield "first"
            await asyncio.sleep(30)
            yield "never"
        except asyncio.CancelledError:
            order.append("read-cancelled")
            raise
        finally:
            order.append("source-closed")

    reader = HeartbeatSource(source(), interval=5.0)
    assert await reader.next() == "first"
    await asyncio.sleep(0.01)  # the pump is now inside the slow step

    await reader.aclose()

    assert order == ["read-cancelled", "source-closed"]


async def test_closing_before_any_read_just_closes_the_source() -> None:
    closed: list[bool] = []

    async def source() -> AsyncIterator[str]:
        try:
            yield "x"
        finally:
            closed.append(True)

    reader = HeartbeatSource(source(), interval=5.0)
    await reader.aclose()
    await reader.aclose()  # idempotent

    assert closed == []  # never started: nothing to finalise, nothing raised


async def test_an_unconsumed_read_ahead_is_released_on_close() -> None:
    closed: list[bool] = []

    async def source() -> AsyncIterator[int]:
        try:
            for i in range(1000):
                yield i
        finally:
            closed.append(True)

    reader = HeartbeatSource(source(), interval=5.0)
    assert await reader.next() == 0
    await reader.aclose()

    assert closed == [True]
    # The source was held back by the one-slot queue: it did not run away.
    assert reader._queue.qsize() <= 1


class _Request:
    """Stands in for a Starlette request that disconnects after a few polls."""

    def __init__(self, polls_until_gone: int) -> None:
        self._left = polls_until_gone

    async def is_disconnected(self) -> bool:
        self._left -= 1
        return self._left < 0


async def test_a_disconnect_ends_the_stream_and_releases_the_source() -> None:
    closed: list[bool] = []

    async def source() -> AsyncIterator[str]:
        try:
            while True:
                yield "chunk"
                await asyncio.sleep(0.001)
        finally:
            closed.append(True)

    frames = [
        frame
        async for frame in sse_stream(
            _Request(polls_until_gone=0), source(), 5.0, heartbeat_interval=0.01
        )
    ]

    assert "event: done" in frames[-1]
    assert closed in ([], [True])  # released if it was ever started
    assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]


async def test_a_source_error_is_reported_in_band_and_the_stream_ends() -> None:
    async def source() -> AsyncIterator[str]:
        yield "ok"
        raise RuntimeError("boom")

    frames = [
        frame
        async for frame in sse_stream(
            _Request(polls_until_gone=100), source(), 5.0, heartbeat_interval=0.5
        )
    ]

    text = "".join(frames)
    assert "data: ok" in text
    assert "event: error" in text
    assert "event: done" in text
