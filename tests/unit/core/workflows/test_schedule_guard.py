"""One replica runs each scheduled fire.

Every process with the scheduler on computed the same fire times and ran all of
them, so a nightly workflow ran once per replica. The schedulers below stand for
replicas: they share a guard's Redis and nothing else.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.workflows import schedule_guard
from baselith.core.workflows.builder import WorkflowDefinition
from baselith.core.workflows.executor import ExecutionStatus, WorkflowResult
from baselith.core.workflows.runtime import RuntimeBusyError
from baselith.core.workflows.schedule import WorkflowScheduler
from baselith.core.workflows.schedule_guard import (
    AlreadyServed,
    RedisFireGuard,
    build_fire_guard,
)

pytestmark = pytest.mark.unit

T0 = datetime(2026, 1, 1, 0, 0, 30, tzinfo=UTC)
FIRST = datetime(2026, 1, 1, 0, 1, tzinfo=UTC)


def _at(minute: int, second: int = 0) -> datetime:
    return datetime(2026, 1, 1, 0, minute, second, tzinfo=UTC)


class _Redis:
    """The commands the guard and its lock issue; ``down`` makes all of them fail."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.down = False
        self.fail_get = False

    def _check(self) -> None:
        if self.down:
            raise ConnectionError("redis is down")

    async def set(self, key: str, value: str, nx: bool = False, px: int = 0) -> Any:
        self._check()
        assert px > 0, "a key without expiry would outlive the workflow"
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def get(self, key: str) -> str | None:
        self._check()
        if self.fail_get:
            raise ConnectionError("lost")
        return self.data.get(key)

    async def delete(self, key: str) -> int:
        self._check()
        return int(self.data.pop(key, None) is not None)

    async def eval(self, script: str, _n: int, key: str, token: str, *_: Any) -> int:
        self._check()
        if self.data.get(key) != token:
            return 0
        if "del" in script:
            del self.data[key]
        return 1

    @property
    def locks(self) -> list[str]:
        return [key for key in self.data if key.startswith("baselithcore:lock:")]


class _Executor:
    def __init__(self) -> None:
        self.runs = 0
        self.started = asyncio.Event()
        self.busy = False
        self.error: Exception | None = None
        self.gate: asyncio.Event | None = None

    async def execute(
        self, workflow: Any, initial_input: Any = None, checkpoint: Any = None
    ) -> WorkflowResult:
        if self.busy:
            raise RuntimeBusyError("full")
        self.runs += 1
        self.started.set()
        if self.error is not None:
            raise self.error
        if self.gate is not None:
            await self.gate.wait()
        return WorkflowResult(workflow_id=workflow.id, status=ExecutionStatus.COMPLETED)


def _replica(redis: _Redis, **kwargs: Any) -> tuple[WorkflowScheduler, _Executor]:
    executor = _Executor()
    scheduler = WorkflowScheduler(
        executor, clock=lambda: T0, fire_guard=RedisFireGuard(redis, **kwargs)
    )
    scheduler.register(WorkflowDefinition(id="w", name="w", schedule="* * * * *"))
    return scheduler, executor


async def test_replicas_passing_together_run_a_fire_once() -> None:
    redis = _Redis()
    replicas = [_replica(redis) for _ in range(4)]

    await asyncio.gather(*(s.run_due(FIRST) for s, _ in replicas))

    assert sum(e.runs for _, e in replicas) == 1


async def test_a_replica_that_wakes_after_the_run_ended_does_not_repeat_it() -> None:
    redis = _Redis()
    (a, ran_a), (b, ran_b) = _replica(redis), _replica(redis)

    assert len(await a.run_due(_at(1, 2))) == 1
    assert redis.locks == []  # the run is over, only the mark is left
    assert await b.run_due(_at(1, 25)) == []

    assert (ran_a.runs, ran_b.runs) == (1, 0)
    assert b.next_run_at("w") == _at(2)


async def test_every_fire_is_served_whoever_wakes_first() -> None:
    redis = _Redis()
    (a, ran_a), (b, ran_b) = _replica(redis), _replica(redis)

    for minute in range(1, 7):
        first, second = (a, b) if minute % 2 else (b, a)
        await first.run_due(_at(minute, 1))
        await second.run_due(_at(minute, 20))

    assert (ran_a.runs, ran_b.runs) == (3, 3)


async def test_a_run_still_going_elsewhere_is_not_overlapped() -> None:
    redis = _Redis()
    (a, ran_a), (b, ran_b) = _replica(redis), _replica(redis)
    ran_a.gate = asyncio.Event()
    going = a.start_due(_at(1, 1))
    await ran_a.started.wait()

    assert await b.run_due(_at(2, 1)) == []  # the 00:02 fire has to wait
    ran_a.gate.set()
    await going[0]
    assert ran_b.runs == 0

    # A served 00:01 only: B learns that, then serves 00:02 even if A is gone.
    await b.run_due(_at(2, 31))
    await b.run_due(_at(2, 32))
    assert ran_b.runs == 1
    assert b.next_run_at("w") == _at(3)


async def test_one_run_serves_every_fire_time_that_passed() -> None:
    redis = _Redis()
    (a, ran_a), (b, ran_b) = _replica(redis), _replica(redis)
    b._entries["w"].next_run_at = _at(3)  # started later than A

    await a.run_due(_at(3, 5))  # catches up on 00:01, 00:02 and 00:03
    await b.run_due(_at(3, 6))

    assert (ran_a.runs, ran_b.runs) == (1, 0)


async def test_a_full_runtime_hands_the_fire_to_another_replica() -> None:
    redis = _Redis()
    (a, ran_a), (b, ran_b) = _replica(redis), _replica(redis)
    ran_a.busy = True

    assert await a.run_due(_at(1, 1)) == []
    assert redis.data == {}  # neither lock nor mark is left behind
    assert len(await b.run_due(_at(1, 2))) == 1

    ran_a.busy = False
    await a.run_due(_at(1, 31))
    assert (ran_a.runs, ran_b.runs) == (0, 1)


async def test_handing_a_fire_back_keeps_the_mark_of_the_one_before() -> None:
    redis = _Redis()
    (a, ran_a), (b, ran_b) = _replica(redis), _replica(redis)
    await a.run_due(_at(1, 1))
    served = dict(redis.data)
    ran_a.busy = True

    await a.run_due(_at(2, 1))

    assert redis.data == served
    await b.run_due(_at(1, 20))
    assert ran_b.runs == 0


@pytest.mark.parametrize("failure", ["down", "fail_get"])
async def test_without_redis_the_run_waits_and_then_happens_once(failure: str) -> None:
    redis = _Redis()
    (a, ran_a), (b, ran_b) = _replica(redis), _replica(redis)
    setattr(redis, failure, True)

    for minute in (1, 2):
        assert await a.run_due(_at(minute, 1)) == []
        assert await b.run_due(_at(minute, 2)) == []
    assert ran_a.runs + ran_b.runs == 0
    assert a.next_run_at("w") == FIRST  # still due

    setattr(redis, failure, False)
    await a.run_due(_at(2, 31))
    await b.run_due(_at(2, 32))
    assert ran_a.runs + ran_b.runs == 1


async def test_a_failed_run_is_served_and_leaves_no_lock() -> None:
    redis = _Redis()
    (a, ran_a), (b, ran_b) = _replica(redis), _replica(redis)
    ran_a.error = RuntimeError("kaput")

    results = await a.run_due(_at(1, 1))
    await b.run_due(_at(1, 2))

    assert results[0].status is ExecutionStatus.FAILED
    assert ran_b.runs == 0
    assert redis.locks == []


async def test_a_cancelled_run_leaves_no_lock_and_is_not_repeated() -> None:
    redis = _Redis()
    (a, ran_a), (b, ran_b) = _replica(redis), _replica(redis)
    ran_a.gate = asyncio.Event()
    (task,) = a.start_due(_at(1, 1))
    await ran_a.started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert redis.locks == []
    await b.run_due(_at(1, 2))
    assert ran_b.runs == 0


async def test_two_deployments_on_one_redis_do_not_serve_each_other() -> None:
    redis = _Redis()
    (a, ran_a), (b, ran_b) = _replica(redis, prefix="x"), _replica(redis, prefix="y")

    await a.run_due(FIRST)
    await b.run_due(FIRST)

    assert (ran_a.runs, ran_b.runs) == (1, 1)


@pytest.mark.parametrize("junk", ["not a date", "2030-01-01T00:00:00"])
async def test_an_unreadable_mark_does_not_stop_the_schedule(junk: str) -> None:
    redis = _Redis()
    guard = RedisFireGuard(redis)
    redis.data["baselithcore:workflow_schedule:served:w"] = junk

    claim = await guard.claim("w", FIRST, FIRST + timedelta(seconds=1))

    assert claim is not None and not isinstance(claim, AlreadyServed)
    await claim.release()


def _storage(monkeypatch: pytest.MonkeyPatch, **values: Any) -> None:
    storage = SimpleNamespace(
        cache_backend="redis",
        cache_redis_url="redis://localhost:6379/1",
        cache_redis_prefix="acme",
    )
    vars(storage).update(values)
    monkeypatch.setattr("baselith.core.config.get_storage_config", lambda: storage)


@pytest.mark.parametrize(
    "values", [{"cache_backend": "local"}, {"cache_redis_url": ""}]
)
def test_no_guard_without_a_shared_redis(
    monkeypatch: pytest.MonkeyPatch, values: dict[str, str]
) -> None:
    _storage(monkeypatch, **values)
    assert build_fire_guard() is None


def test_the_guard_uses_the_cache_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    _storage(monkeypatch)
    calls: list[tuple[str, bool]] = []

    def create(url: str, *, decode_responses: bool) -> str:
        calls.append((url, decode_responses))
        return "client"

    monkeypatch.setattr("baselith.core.cache.redis_cache.create_redis_client", create)
    guard = build_fire_guard()

    assert isinstance(guard, schedule_guard.RedisFireGuard)
    assert (guard._redis, guard._prefix) == ("client", "acme")
    assert calls == [("redis://localhost:6379/1", True)]


def test_a_client_that_cannot_be_built_leaves_the_scheduler_unguarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _storage(monkeypatch)

    def create(url: str, *, decode_responses: bool) -> None:
        raise RuntimeError("redis package is not installed.")

    monkeypatch.setattr("baselith.core.cache.redis_cache.create_redis_client", create)
    assert build_fire_guard() is None
