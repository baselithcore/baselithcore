"""A job's loop closes the async database pools it opened, and only those."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from typing import Any

import pytest

from baselith.core.db import connection
from baselith.core.task_queue import jobs as jobs_package
from baselith.core.task_queue.job_loop import job_loop, run_in_job_loop


class FakePool:
    def __init__(self, error: Exception | None = None) -> None:
        self.closed = True
        self.loops: list[asyncio.AbstractEventLoop] = []
        self.error = error

    async def open(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True
        self.loops.append(asyncio.get_running_loop())
        if self.error is not None:
            raise self.error


@pytest.fixture(autouse=True)
def no_pools(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("_ASYNC_POOL", "_ASYNC_REPLICA_POOL"):
        monkeypatch.setattr(connection, name, None)
        monkeypatch.setattr(connection, f"{name}_OPENED", False)


async def _use(name: str, pool: Any) -> asyncio.AbstractEventLoop:
    setattr(connection, name, pool)
    await pool.open()
    setattr(connection, f"{name}_OPENED", True)
    return asyncio.get_running_loop()


@pytest.mark.parametrize("name", ["_ASYNC_POOL", "_ASYNC_REPLICA_POOL"])
def test_the_pool_is_closed_on_the_loop_that_opened_it(name: str) -> None:
    pool = FakePool()
    loop = run_in_job_loop(_use(name, pool))
    assert pool.closed
    assert pool.loops == [loop]
    # psycopg cannot reopen a closed pool, so the next job must build its own.
    assert getattr(connection, name) is None
    assert getattr(connection, f"{name}_OPENED") is False


def test_a_pool_that_was_already_open_is_left_alone() -> None:
    pool = FakePool()
    asyncio.run(_use("_ASYNC_POOL", pool))

    async def work() -> str:
        return "done"

    assert run_in_job_loop(work()) == "done"
    assert not pool.closed
    assert connection._ASYNC_POOL is pool


def test_the_pool_is_closed_when_the_job_fails() -> None:
    pool = FakePool()

    async def work() -> None:
        await _use("_ASYNC_POOL", pool)
        raise ValueError("the job's own error")

    with pytest.raises(ValueError, match="the job's own error"):
        run_in_job_loop(work())
    assert pool.closed
    assert connection._ASYNC_POOL is None


def test_a_pool_that_fails_to_close_does_not_fail_the_job() -> None:
    pool = FakePool(error=RuntimeError("close"))
    run_in_job_loop(_use("_ASYNC_POOL", pool))
    assert connection._ASYNC_POOL is None


def test_calls_on_one_runner_share_the_pool() -> None:
    pool = FakePool()
    with job_loop() as runner:
        runner.run(_use("_ASYNC_POOL", pool))
        assert not pool.closed
        runner.run(asyncio.sleep(0))
        assert not pool.closed
    assert pool.closed


def test_a_task_the_job_left_behind_cannot_open_a_new_pool() -> None:
    pool = FakePool()
    seen: list[Any] = []

    async def straggler() -> None:
        try:
            await asyncio.sleep(60)
        finally:
            seen.append(connection._ASYNC_POOL)

    async def work() -> asyncio.Task[None]:
        await _use("_ASYNC_POOL", pool)
        task = asyncio.ensure_future(straggler())
        await asyncio.sleep(0)
        return task

    run_in_job_loop(work())
    assert seen == [pool]


def test_no_job_drives_a_loop_of_its_own() -> None:
    jobs = Path(jobs_package.__file__).parent
    offenders = [
        f"{path.name}:{node.lineno}"
        for path in sorted(jobs.glob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and ast.unparse(node.func)
        in {"asyncio.run", "asyncio.Runner", "asyncio.new_event_loop"}
    ]
    assert offenders == [], "use baselith.core.task_queue.job_loop"
