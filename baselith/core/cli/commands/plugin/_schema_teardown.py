"""Make ``baselith plugin schema-init`` end once its report is printed.

The run instantiates every enabled plugin and lets each build its schema, and
several of them open a psycopg pool of their own on the way (the core pools,
but also a plugin's own database). Nothing closes those pools, so the process
used to outlive its report: an open pool keeps retrying a connection it cannot
make (a one-off container that reaches the runtime database but not a
plugin's), ``asyncio.run`` then waits up to five minutes for the executor
thread resolving that host, and the interpreter joins it for good at exit. A
deploy step that never returns blocks the deploy as surely as one that fails.

So the end of the run is bounded here:

1. :func:`close_open_pools` closes every psycopg pool still open, core or
   plugin, each with a timeout;
2. :func:`run_bounded` drives the coroutine on its own loop and gives the
   default executor :data:`EXECUTOR_GRACE` seconds, not five minutes;
3. :func:`exit_if_stuck` ends the process with the run's own exit code when a
   non-daemon thread is still alive after all that. The report is already on
   stdout and the schema work is committed (the pools are autocommit), so only
   the stray thread's own unfinished work is lost, and it is named on stderr.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import os
import sys
import threading
from collections.abc import Callable, Coroutine
from typing import Any, cast

logger = logging.getLogger(__name__)

__all__ = [
    "EXECUTOR_GRACE",
    "POOL_CLOSE_TIMEOUT",
    "close_open_pools",
    "exit_if_stuck",
    "run_bounded",
]

#: Seconds each pool may take to close.
POOL_CLOSE_TIMEOUT = 5.0
#: Seconds the default executor's threads get to finish once the run is over.
EXECUTOR_GRACE = 10.0


async def close_open_pools(
    timeout: float = POOL_CLOSE_TIMEOUT,
    *,
    async_type: Any = None,
    sync_type: Any = None,
) -> int:
    """Close every psycopg pool this process still holds open; how many were.

    The core pools are closed through their own functions, so the module
    state is reset as well; any other pool (a plugin's own) is found by type
    (``async_type`` / ``sync_type``, default psycopg_pool's two classes). A
    pool that fails to close is left to :func:`exit_if_stuck`.
    """
    from psycopg_pool import AsyncConnectionPool, ConnectionPool

    from baselith.core.db.connection import close_async_pool, close_pool

    async_type = AsyncConnectionPool if async_type is None else async_type
    sync_type = ConnectionPool if sync_type is None else sync_type

    closed = 0
    for step in (close_async_pool(), asyncio.to_thread(close_pool)):
        try:
            await asyncio.wait_for(step, timeout)
        except Exception as exc:  # the exit is bounded anyway (exit_if_stuck)
            logger.warning(
                "schema_init_core_pool_close_failed error=%s", type(exc).__name__
            )
    for pool in _open_instances(async_type):
        closed += 1
        try:
            await asyncio.wait_for(pool.close(timeout=timeout), timeout + 1)
        except Exception as exc:  # the exit is bounded anyway (exit_if_stuck)
            logger.warning("schema_init_pool_close_failed error=%s", type(exc).__name__)
    for sync_pool in _open_instances(sync_type):
        closed += 1
        try:
            await asyncio.wait_for(
                asyncio.to_thread(sync_pool.close, timeout), timeout + 1
            )
        except Exception as exc:  # the exit is bounded anyway (exit_if_stuck)
            logger.warning("schema_init_pool_close_failed error=%s", type(exc).__name__)
    return closed


def _open_instances(cls: Any) -> list[Any]:
    """Every live, open instance of ``cls`` (nothing when ``cls`` is not a class)."""
    if not isinstance(cls, type):  # a test double replacing the driver class
        return []
    return [
        o
        for o in gc.get_objects()
        if isinstance(o, cls) and not getattr(o, "closed", True)
    ]


def run_bounded(
    main: Coroutine[Any, Any, int], *, grace: float = EXECUTOR_GRACE
) -> int:
    """Run ``main``, close the open pools, and shut the loop down within ``grace``.

    Unlike :func:`asyncio.run`, which waits up to five minutes for the default
    executor, a thread still busy after ``grace`` seconds is left behind (see
    :func:`exit_if_stuck`).
    """
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(main)
        finally:
            loop.run_until_complete(close_open_pools())
            _cancel_leftovers(loop)
            loop.run_until_complete(loop.shutdown_asyncgens())
            # BaseEventLoop: the abstract class does not declare the timeout.
            base = cast(asyncio.BaseEventLoop, loop)
            loop.run_until_complete(base.shutdown_default_executor(grace))
    finally:
        asyncio.set_event_loop(None)
        loop.close()


def _cancel_leftovers(loop: asyncio.AbstractEventLoop) -> None:
    """Cancel the tasks the run left (pool workers, schedulers) and let them end."""
    pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
    for task in pending:
        task.cancel()
    if pending:
        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))


def stuck_threads() -> list[threading.Thread]:
    """Alive non-daemon threads other than this one: they would block the exit."""
    me = threading.current_thread()
    return [t for t in threading.enumerate() if t is not me and not t.daemon]


def exit_if_stuck(code: int, *, hard_exit: Callable[[int], object] = os._exit) -> None:
    """End the process with ``code`` now if a stray thread would keep it alive."""
    stuck = stuck_threads()
    if not stuck:
        return
    names = ", ".join(sorted(t.name for t in stuck))
    print(
        f"schema-init: done; ending the process past {len(stuck)} stray thread(s): "
        f"{names}",
        file=sys.stderr,
    )
    sys.stdout.flush()
    sys.stderr.flush()
    hard_exit(code)
