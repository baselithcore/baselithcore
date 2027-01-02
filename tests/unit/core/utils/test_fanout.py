"""``run_fanout``: units that overlap, and never outlive the call that started them.

``asyncio.gather`` on a plain coroutine list leaves the siblings of a failed
unit running after the caller already reported the failure. ``run_fanout``
cancels and awaits them. A durable pause (a human approval wanted by one unit)
is not a failure: the units already in flight finish their step, so their work
is recorded and a resumed run replays it, and the ones not yet started do not
begin.
"""

from __future__ import annotations

import asyncio

import pytest

from baselith.core.utils.fanout import FanoutHalted, Halt, run_fanout

pytestmark = pytest.mark.unit


class _Pause(Exception):
    """Stands in for ``ApprovalPendingError``."""


async def test_results_come_back_in_submission_order() -> None:
    async def unit(value: int, delay: float) -> int:
        await asyncio.sleep(delay)
        return value

    out = await run_fanout(
        [
            lambda halt: unit(1, 0.03),
            lambda halt: unit(2, 0.0),
            lambda halt: unit(3, 0.01),
        ]
    )
    assert out == [1, 2, 3]


async def test_units_overlap_up_to_the_limit() -> None:
    running = 0
    peak = 0

    async def unit(halt: Halt) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1

    await run_fanout([unit] * 9, limit=3)
    assert peak == 3


async def test_an_empty_fanout_is_an_empty_result() -> None:
    assert await run_fanout([]) == []


async def test_the_first_failure_cancels_and_awaits_the_siblings() -> None:
    cancelled: list[str] = []
    finished: list[str] = []

    async def slow(name: str, halt: Halt) -> None:
        try:
            await asyncio.sleep(1.0)
            finished.append(name)
        except asyncio.CancelledError:
            cancelled.append(name)
            raise

    async def boom(halt: Halt) -> None:
        await asyncio.sleep(0.005)
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await run_fanout(
            [lambda h: slow("a", h), boom, lambda h: slow("b", h)],
        )
    # Awaited, not merely asked: by the time the call returned, they were done.
    assert sorted(cancelled) == ["a", "b"]
    assert finished == []


async def test_a_cancelled_caller_cancels_every_unit() -> None:
    cancelled: list[int] = []

    async def slow(i: int, halt: Halt) -> None:
        try:
            await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            cancelled.append(i)
            raise

    task = asyncio.ensure_future(
        run_fanout([lambda h, i=i: slow(i, h) for i in range(3)])
    )
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sorted(cancelled) == [0, 1, 2]


async def test_a_pause_lets_units_in_flight_finish_and_skips_the_queued() -> None:
    started: list[int] = []
    finished: list[int] = []

    async def worker(i: int, halt: Halt) -> int:
        started.append(i)
        await asyncio.sleep(0.03)
        finished.append(i)
        return i

    async def pauser(halt: Halt) -> int:
        started.append(99)
        await asyncio.sleep(0.005)
        raise _Pause("approval")

    with pytest.raises(_Pause):
        await run_fanout(
            [
                lambda h: worker(0, h),
                pauser,
                lambda h: worker(2, h),
                lambda h: worker(3, h),
            ],
            limit=3,
            drain=(_Pause,),
        )
    # 0 and 2 were in flight with the pauser (limit 3): they finished their
    # work. 3 was still queued: it never began.
    assert sorted(finished) == [0, 2]
    assert 3 not in started


async def test_a_failure_beats_a_pause() -> None:
    async def pauser(halt: Halt) -> None:
        await asyncio.sleep(0.005)
        raise _Pause("approval")

    async def failing(halt: Halt) -> None:
        await asyncio.sleep(0.02)
        raise RuntimeError("real failure")

    with pytest.raises(RuntimeError, match="real failure"):
        await run_fanout([pauser, failing], drain=(_Pause,))


async def test_the_first_pause_in_submission_order_is_the_one_raised() -> None:
    async def pause(label: str, delay: float, halt: Halt) -> None:
        await asyncio.sleep(delay)
        raise _Pause(label)

    with pytest.raises(_Pause, match="first"):
        await run_fanout(
            [lambda h: pause("first", 0.02, h), lambda h: pause("second", 0.0, h)],
            drain=(_Pause,),
        )


async def test_a_chain_sees_the_pause_through_its_halt() -> None:
    """A unit made of steps stops between steps, never inside one."""
    steps: list[str] = []

    async def chain(halt: Halt) -> None:
        for step in ("one", "two", "three"):
            if halt.is_set():
                raise FanoutHalted
            await asyncio.sleep(0.02)
            steps.append(step)

    async def pauser(halt: Halt) -> None:
        await asyncio.sleep(0.01)
        raise _Pause("approval")

    with pytest.raises(_Pause):
        await run_fanout([chain, pauser], drain=(_Pause,))
    # the step in flight when the pause came completed; no later one began
    assert steps == ["one"]


async def test_a_nested_fanout_stops_when_its_parent_pauses() -> None:
    inner_started: list[int] = []

    async def inner_unit(i: int, halt: Halt) -> None:
        inner_started.append(i)
        await asyncio.sleep(0.02)

    async def branch(halt: Halt) -> None:
        # one slot: the second unit is queued while the parent pauses
        await run_fanout(
            [lambda h: inner_unit(0, h), lambda h: inner_unit(1, h)],
            limit=1,
            drain=(_Pause,),
            parent=halt,
        )

    async def pauser(halt: Halt) -> None:
        await asyncio.sleep(0.005)
        raise _Pause("approval")

    with pytest.raises(_Pause):
        await run_fanout([branch, pauser], drain=(_Pause,))
    assert inner_started == [0]


async def test_without_drain_types_a_pause_like_error_is_just_a_failure() -> None:
    async def pauser(halt: Halt) -> None:
        raise _Pause("approval")

    ended: list[str] = []

    async def slow(halt: Halt) -> None:
        try:
            await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            ended.append("cancelled")
            raise
        ended.append("finished")

    with pytest.raises(_Pause):
        await run_fanout([pauser, slow])
    # Cancelled, as after any failure; a pause would have let it finish.
    assert ended == ["cancelled"]
