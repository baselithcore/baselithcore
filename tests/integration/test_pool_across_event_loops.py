"""The async pool keeps lending connections after the event loop that opened it ends.

A background job calls ``asyncio.run`` more than once in a process, and each call
is a new event loop, while the pool is one per process. A connection must therefore
be back in the pool by the time its ``async with`` block ends. A psycopg pool built
with a ``reset`` hook leaves that to a worker task of the first loop: once the loop
is gone the connection never returns and later checkouts wait until they time out.

    BASELITH_TEST_REAL_DB=1 python -m pytest tests/integration/test_pool_across_event_loops.py
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import pytest

from baselith.core.db import connection

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("BASELITH_TEST_REAL_DB", "").strip().lower()
        not in {"1", "true", "yes"},
        reason="set BASELITH_TEST_REAL_DB=1 to run against a real Postgres",
    ),
]


def test_every_loop_gets_a_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connection, "_ASYNC_POOL", None)
    monkeypatch.setattr(connection, "_ASYNC_POOL_OPENED", False)
    monkeypatch.setattr(connection, "DB_POOL_TIMEOUT", 3)
    monkeypatch.setattr(connection, "DB_POOL_CHECK_SKIP_SECONDS", 1.0)

    async def fill() -> None:
        # A loop that ends while the pool is still opening a connection hangs on a
        # psycopg worker that swallows the cancellation. That is not the behaviour
        # under test: fill the pool before the first checkout.
        pool = connection._get_async_pool()
        await pool.open()
        await pool.wait(timeout=10)

    async def one() -> int:
        async with connection.get_async_cursor() as cur:
            await cur.execute("SELECT 1 AS one")
            row = await cur.fetchone()
        return int(row["one"] if isinstance(row, dict) else row[0])

    # More loops than the pool keeps open, so a connection that is not
    # returned shows up as a timeout.
    loops = connection.DB_POOL_MIN_SIZE + 3
    asyncio.run(fill())
    assert [asyncio.run(one()) for _ in range(loops)] == [1] * loops


_SHORT_JOBS = """
from baselith.core.db.connection import get_async_cursor
from baselith.core.task_queue.job_loop import run_in_job_loop

async def work():
    async with get_async_cursor() as cur:
        await cur.execute("SELECT 1")

for _ in range(30):
    run_in_job_loop(work())
print("finished")
"""


def test_a_job_shorter_than_the_pool_warmup_ends() -> None:
    # The query is over while the pool still opens its other connections. In a
    # process of its own, because the failure is a loop that never ends.
    done = subprocess.run(
        [sys.executable, "-c", _SHORT_JOBS],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.stdout.strip().endswith("finished"), done.stderr[-2000:]
