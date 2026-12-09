"""Bounded DELETE batches for retention and purge sweeps.

A sweep that deletes "everything older than the horizon" in one statement holds
a long transaction on a table other requests are writing to, bloats the table
in one burst, and dies against ``DB_STATEMENT_TIMEOUT_MS`` (30 s by default)
exactly when it has the most to do, after which the next run starts over. Run
it as a loop of bounded statements instead: each batch is its own short
transaction (the pool is autocommit, so one checkout is one commit), the sweep
makes progress however large the backlog, and a cancellation or a failure loses
at most the batch in flight.

The statement is the caller's. It must delete *at most* the batch size, bind the
batch size as its **last** placeholder (in the subselect's ``LIMIT %s``), and
select rows the same way on every run, so that a batch which removes fewer rows
than the size really means "no more match". The loop yields to the event loop
between batches and never sleeps, so a background sweep cannot starve requests
but also does not idle on a table with a backlog.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any

from baselith.core.db.connection import get_async_cursor
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = ["MAX_BATCHES", "delete_in_batches"]

#: Upper bound on batches per call, so a statement that keeps matching (a writer
#: re-inserting what is deleted) cannot loop for ever. 100,000 batches of the
#: default 5,000 rows is half a billion rows.
MAX_BATCHES = 100_000


def _batch_rows() -> int:
    from baselith.core.config.retention import get_retention_config

    return get_retention_config().delete_batch_rows


async def delete_in_batches(
    statement: str,
    params: Sequence[Any] = (),
    *,
    batch_rows: int | None = None,
    progress: Callable[[int], None] | None = None,
    max_batches: int = MAX_BATCHES,
    cursor_factory: Callable[[], AbstractAsyncContextManager[Any]] | None = None,
) -> int:
    """Run a ``DELETE`` repeatedly, a bounded batch at a time, until none remain.

    Args:
        statement: A ``DELETE`` that removes at most the batch size and binds
            that size as its last ``%s`` (e.g. ``... WHERE id IN (SELECT id ...
            LIMIT %s)``).
        params: The statement's parameters before the batch size.
        batch_rows: Rows per batch; ``None`` reads ``RETENTION_DELETE_BATCH_ROWS``.
        progress: Called with each batch's row count as soon as that batch has
            committed. A caller whose report must stay exact when a later batch
            fails (the tenant purge, whose counts feed an erasure receipt) takes
            its totals from here rather than from the return value.
        max_batches: Safety bound on the loop.
        cursor_factory: Yields the cursor for one batch (an async context
            manager). A store passes its own module's accessor so that the
            connection it already uses, and its tests already fake, serves the
            batches too; ``None`` uses :func:`baselith.core.db.connection.get_async_cursor`.

    Returns:
        The total number of rows deleted. If a batch raises, the exception
        propagates; batches already committed stay committed.
    """
    size = batch_rows if batch_rows is not None else _batch_rows()
    connect = cursor_factory or get_async_cursor
    total = 0
    for _ in range(max_batches):
        async with connect() as cur:
            await cur.execute(statement, (*params, size))
            # psycopg reports -1 when the count is unknown; never surface it.
            removed = max(int(cur.rowcount or 0), 0)
        total += removed
        if progress is not None and removed:
            progress(removed)
        if removed < size:
            return total
        await asyncio.sleep(0)
    logger.warning("batched_delete_bound_reached", extra={"deleted": total})
    return total
