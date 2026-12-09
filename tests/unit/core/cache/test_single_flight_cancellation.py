"""Cancellation and failure of a single-flight call must not leak into the event loop.

The flight keeps one plain ``Future`` the owner resolves and the waiters read. Three
things went wrong around it in production (a caller that cancels a call outliving its
budget, ``wait_for`` -> ``run_in_executor`` -> ``SingleFlight``):

* a factory that failed, or an owner that was cancelled, left its exception on that
  Future with no one to read it, so asyncio logged an ERROR "Future exception was never
  retrieved" for an error the owner was already raising;
* a waiter that was cancelled cancelled the Future the owner and the other waiters
  share, and the owner then failed with ``InvalidStateError`` after computing its value;
* a waiter inherited the cancellation of an owner it had nothing to do with.
"""

from __future__ import annotations

import asyncio
import gc
from collections.abc import Awaitable, Callable

import pytest

from baselith.core.cache.single_flight import SingleFlight


async def _loop_errors(scenario: Callable[[], Awaitable[None]]) -> list[str]:
    """Run ``scenario`` and return what the loop's exception handler was told.

    asyncio reports an unretrieved Future exception from ``Future.__del__`` through
    ``loop.call_exception_handler``, so a handler that records the messages sees exactly
    what the production log line came from. The collection is forced, as the Future sits
    in a reference cycle with the exception it holds.
    """
    loop = asyncio.get_running_loop()
    seen: list[str] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: seen.append(str(ctx.get("message"))))
    try:
        await scenario()
        await asyncio.sleep(0)
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)
    return seen


@pytest.mark.asyncio
async def test_failed_factory_without_waiters_leaves_nothing_unretrieved() -> None:
    sf: SingleFlight[int] = SingleFlight()

    async def boom() -> int:
        raise RuntimeError("upstream 503")

    async def scenario() -> None:
        with pytest.raises(RuntimeError, match="upstream 503"):
            await sf.do("k", boom)

    assert await _loop_errors(scenario) == []
    assert sf.in_flight() == 0


@pytest.mark.asyncio
async def test_owner_cancelled_by_a_timeout_leaves_nothing_unretrieved() -> None:
    sf: SingleFlight[int] = SingleFlight()

    async def slow() -> int:
        await asyncio.sleep(30)
        return 1

    async def scenario() -> None:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(sf.do("k", slow), timeout=0.05)

    assert await _loop_errors(scenario) == []
    assert sf.in_flight() == 0


@pytest.mark.asyncio
async def test_a_cancelled_waiter_does_not_poison_the_flight() -> None:
    sf: SingleFlight[str] = SingleFlight()
    runs = 0

    async def work() -> str:
        nonlocal runs
        runs += 1
        await asyncio.sleep(0.1)
        return "value"

    owner = asyncio.create_task(sf.do("k", work))
    await asyncio.sleep(0.01)
    quitter = asyncio.create_task(sf.do("k", work))
    stayer = asyncio.create_task(sf.do("k", work))
    await asyncio.sleep(0.01)
    quitter.cancel()

    assert await owner == "value"
    assert await stayer == "value"
    with pytest.raises(asyncio.CancelledError):
        await quitter
    assert runs == 1
    assert sf.in_flight() == 0


@pytest.mark.asyncio
async def test_a_cancelled_owner_hands_the_flight_to_a_waiter() -> None:
    sf: SingleFlight[str] = SingleFlight()
    started = asyncio.Event()

    async def doomed() -> str:
        started.set()
        await asyncio.sleep(30)
        return "never"

    async def takeover() -> str:
        return "from the waiter"

    owner = asyncio.create_task(sf.do("k", doomed))
    await started.wait()
    waiter = asyncio.create_task(sf.do("k", takeover))
    await asyncio.sleep(0.01)
    owner.cancel()

    # The waiter never asked for the owner's cancellation: it runs the work itself.
    assert await waiter == "from the waiter"
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert sf.in_flight() == 0


@pytest.mark.asyncio
async def test_a_key_is_free_again_after_its_owner_was_cancelled() -> None:
    sf: SingleFlight[int] = SingleFlight()

    async def slow() -> int:
        await asyncio.sleep(30)
        return 1

    async def fast() -> int:
        return 2

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(sf.do("k", slow), timeout=0.05)

    assert sf.in_flight() == 0
    assert await sf.do("k", fast) == 2


@pytest.mark.asyncio
async def test_a_waiter_still_receives_the_owners_exception() -> None:
    sf: SingleFlight[int] = SingleFlight()

    async def boom() -> int:
        await asyncio.sleep(0.02)
        raise RuntimeError("boom")

    async def scenario() -> None:
        results = await asyncio.gather(
            sf.do("k", boom), sf.do("k", boom), return_exceptions=True
        )
        assert [type(r) for r in results] == [RuntimeError, RuntimeError]

    assert await _loop_errors(scenario) == []
