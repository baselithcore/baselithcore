"""The event loop of a background job, and the database pools opened on it.

A job is a plain function that drives async code on a loop of its own. The async
database pool is one per process but belongs to the loop that opened it, and
psycopg needs it closed before that loop ends: a worker task that is still opening
a connection takes the loop's cancellation for a failed attempt and tries again,
so the loop never finishes and the job hangs after its work is done.

Run a job's coroutine with :func:`run_in_job_loop`, or take the runner from
:func:`job_loop` when several must share one loop. Never ``asyncio.run``.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Coroutine, Iterator
from contextlib import contextmanager
from typing import Any

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

#: Attributes of ``baselith.core.db.connection``: each async pool, and whether it
#: has been opened.
_POOLS = (
    ("_ASYNC_POOL", "_ASYNC_POOL_OPENED"),
    ("_ASYNC_REPLICA_POOL", "_ASYNC_REPLICA_POOL_OPENED"),
)


def _pools() -> dict[str, Any]:
    """The async pools that exist now, by attribute name.

    Looked up, not imported: a job that never touches the database must not pay
    for loading the driver.
    """
    module = sys.modules.get("baselith.core.db.connection")
    found = {name: getattr(module, name, None) for name, _ in _POOLS}
    return {name: pool for name, pool in found.items() if pool is not None}


async def _close(pools: dict[str, Any]) -> None:
    for name, pool in pools.items():
        if pool.closed:
            continue
        try:
            await pool.close()
        except Exception as exc:  # the job itself is over: keep its outcome
            logger.warning(
                "job_pool_close_failed pool=%s error=%s", name, type(exc).__name__
            )


def _forget(pools: dict[str, Any]) -> None:
    """Drop closed pools: psycopg cannot reopen one, so the next use builds its own."""
    module = sys.modules.get("baselith.core.db.connection")
    for name, opened in _POOLS:
        if name in pools and getattr(module, name, None) is pools[name]:
            setattr(module, name, None)
            setattr(module, opened, False)


async def _stop_what_the_job_started() -> None:
    """Plugins, pending memory writes, audit events: see ``bootstrap.worker``.

    Looked up, not imported: only a worker process has anything to stop.
    """
    bootstrap = sys.modules.get("baselith.core.bootstrap.worker")
    if bootstrap is not None:
        await bootstrap.wind_down()


@contextmanager
def job_loop() -> Iterator[asyncio.Runner]:
    """A runner whose loop closes the async pools opened on it before it ends.

    What the job started is stopped first: it may still need those pools. A pool that was already open belongs to another loop and is left alone.
    """
    before = [pool for pool in _pools().values() if not pool.closed]
    mine: dict[str, Any] = {}
    try:
        with asyncio.Runner() as runner:
            try:
                yield runner
            finally:
                try:
                    runner.run(_stop_what_the_job_started())
                except Exception as exc:  # RQ's job timeout can land here
                    logger.warning("job_wind_down_failed error=%s", repr(exc))
                mine = {
                    name: pool
                    for name, pool in _pools().items()
                    if not any(pool is other for other in before)
                }
                if mine:
                    runner.run(_close(mine))
    finally:
        # Only once the loop is gone: a task it still had to cancel could
        # otherwise open a new pool on it.
        _forget(mine)


def run_in_job_loop[T](work: Coroutine[Any, Any, T]) -> T:
    """Run ``work`` to completion on a loop of its own, as ``asyncio.run`` would."""
    with job_loop() as runner:
        return runner.run(work)


__all__ = ["job_loop", "run_in_job_loop"]
