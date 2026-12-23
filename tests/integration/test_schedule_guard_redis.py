"""Integration test: replicas share scheduled fires through a real Redis.

Runs only against a reachable Redis, and only with the real-service opt-in::

    docker compose up -d redis
    BASELITH_TEST_REAL_REDIS=1 python -m pytest tests/integration/test_schedule_guard_redis.py

The unit tests use a stub. What only a server decides is whether ``SET NX PX``,
the release and renew scripts and the string replies behave as the guard
assumes, with one client per replica.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from baselith.core.workflows.builder import WorkflowDefinition
from baselith.core.workflows.executor import ExecutionStatus, WorkflowResult
from baselith.core.workflows.schedule import WorkflowScheduler
from baselith.core.workflows.schedule_guard import RedisFireGuard

pytestmark = [pytest.mark.integration]

REDIS_URL = os.environ.get("BASELITH_TEST_REDIS_URL", "redis://localhost:6379/0")
REPLICAS = 5


def _at(minute: int, second: int = 0) -> datetime:
    return datetime(2026, 1, 1, 0, minute, second, tzinfo=UTC)


@pytest.fixture
async def clients() -> AsyncIterator[tuple[str, list[Any]]]:
    if os.environ.get("BASELITH_TEST_REAL_REDIS") != "1":
        pytest.skip("set BASELITH_TEST_REAL_REDIS=1 (and run a Redis) to enable")
    from redis.asyncio import Redis

    prefix = f"itest-{uuid.uuid4().hex[:8]}"
    opened = [Redis.from_url(REDIS_URL, decode_responses=True) for _ in range(REPLICAS)]
    try:
        await opened[0].ping()
    except Exception as exc:
        pytest.skip(f"Redis not reachable at {REDIS_URL}: {exc}")
    try:
        yield prefix, opened
    finally:
        keys = [key async for key in opened[0].scan_iter(f"*{prefix}*")]
        if keys:
            await opened[0].delete(*keys)
        for client in opened:
            await client.aclose()


async def test_each_fire_runs_on_one_replica(clients: tuple[str, list[Any]]) -> None:
    prefix, opened = clients
    runs: list[int] = []

    class _Executor:
        async def execute(
            self, workflow: Any, initial_input: Any = None, checkpoint: Any = None
        ) -> WorkflowResult:
            runs.append(1)
            await asyncio.sleep(0.01)
            return WorkflowResult(
                workflow_id=workflow.id, status=ExecutionStatus.COMPLETED
            )

    replicas = []
    for client in opened:
        scheduler = WorkflowScheduler(
            _Executor(),
            clock=lambda: _at(0, 30),
            fire_guard=RedisFireGuard(client, prefix=prefix),
        )
        scheduler.register(WorkflowDefinition(id="w", name="w", schedule="* * * * *"))
        replicas.append(scheduler)

    for minute in range(1, 6):
        await asyncio.gather(*(s.run_due(_at(minute, 1)) for s in replicas))
        assert len(runs) == minute
        # A replica that found the lock taken left the fire due, and has to find
        # it served at its next pass.
        for index, scheduler in enumerate(replicas):
            await scheduler.run_due(_at(minute, 31 + index))
        assert len(runs) == minute

    assert all(s.next_run_at("w") == _at(6) for s in replicas)
    assert [k async for k in opened[0].scan_iter(f"baselithcore:lock:{prefix}*")] == []
    mark = f"{prefix}:workflow_schedule:served:w"
    assert 0 < await opened[0].pttl(mark) <= 7 * 24 * 3600 * 1000
