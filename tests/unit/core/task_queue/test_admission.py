"""Admission control at enqueue: queue depth and tenant in-flight caps.

Both caps are off by default. With them on, a job is refused at the door (the
queue is not grown, no status is written) when the queue already holds too many
waiting jobs or the tenant already has too many queued or running; a job stops
counting when it ends, and a job lost with its worker stops counting at its own
deadline.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rq.job import Job

import baselith.plugins.api_routers.routes.async_runs as async_runs_module
from baselith.core.config.task_queue import TaskQueueConfig
from baselith.core.middleware import require_user
from baselith.core.task_queue.admission import (
    REASON_QUEUE_FULL,
    REASON_TENANT_BUSY,
    TaskAdmissionError,
    admit,
    release,
)
from baselith.core.task_queue.scheduler import TaskScheduler, enqueue_task
from baselith.core.task_queue.status import TaskStatus, TaskTracker
from baselith.plugins.api_routers.routes.async_runs import router

pytestmark = [pytest.mark.unit]


class _Pipe:
    def __init__(self, redis: _Redis) -> None:
        self.redis, self.ops = redis, []

    def __getattr__(self, name: str) -> Any:
        def record(*args: Any, **kwargs: Any) -> _Pipe:
            self.ops.append((name, args, kwargs))
            return self

        return record

    def execute(self) -> list[Any]:
        return [getattr(self.redis, n)(*a, **k) for n, a, k in self.ops]

    def __enter__(self) -> _Pipe:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class _Redis:
    """Sorted sets, hashes and expiry: what admission and the tracker use."""

    def __init__(self) -> None:
        self.zsets: dict[str, dict[str, float]] = {}
        self.hashes: dict[str, dict[str, bytes]] = {}

    def pipeline(self, transaction: bool = False) -> _Pipe:
        return _Pipe(self)

    def zremrangebyscore(self, key: str, low: Any, high: float) -> int:
        members = self.zsets.get(key, {})
        gone = [m for m, score in members.items() if score <= high]
        for member in gone:
            del members[member]
        return len(gone)

    def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)

    def zcard(self, key: str) -> int:
        return len(self.zsets.get(key, {}))

    def zrem(self, key: str, member: str) -> int:
        return 1 if self.zsets.get(key, {}).pop(member, None) is not None else 0

    def expire(self, key: str, seconds: int) -> bool:
        return True

    def hset(self, key: str, mapping: dict[str, Any]) -> None:
        self.hashes.setdefault(key, {}).update(
            {k: str(v).encode() for k, v in mapping.items()}
        )

    def hget(self, key: str, field: str) -> bytes | None:
        return self.hashes.get(key, {}).get(field)


def _queue(count: int = 0) -> MagicMock:
    queue = MagicMock()
    queue.name = "default"
    queue.count = count
    job = MagicMock(spec=Job)
    job.id = "rq-assigned"
    queue.enqueue.return_value = job
    return queue


def _admit(redis: _Redis, queue: Any, job_id: str, **caps: Any) -> bool:
    return admit(
        redis,
        queue,
        caps.pop("tenant", "acme"),
        job_id,
        max_depth=caps.pop("max_depth", 0),
        max_tenant_inflight=caps.pop("max_tenant", 0),
        timeout=caps.pop("timeout", 60),
        attempts=caps.pop("attempts", 1),
        **caps,
    )


class TestDepthCap:
    def test_refused_when_the_queue_holds_the_cap(self) -> None:
        with pytest.raises(TaskAdmissionError) as refused:
            _admit(_Redis(), _queue(count=10), "j", max_depth=10)
        assert refused.value.reason == REASON_QUEUE_FULL
        assert refused.value.retry_after > 0

    def test_admitted_below_the_cap(self) -> None:
        assert _admit(_Redis(), _queue(count=9), "j", max_depth=10) is False

    def test_off_by_default(self) -> None:
        assert _admit(_Redis(), _queue(count=10**6), "j") is False


class TestTenantCap:
    def test_the_nth_plus_one_job_is_refused(self) -> None:
        redis = _Redis()
        for i in range(3):
            assert _admit(redis, _queue(), f"j{i}", max_tenant=3) is True
        with pytest.raises(TaskAdmissionError) as refused:
            _admit(redis, _queue(), "j3", max_tenant=3)
        assert refused.value.reason == REASON_TENANT_BUSY
        assert redis.zcard("task:inflight:acme") == 3  # the refused one left no trace

    def test_another_tenant_is_not_affected(self) -> None:
        redis = _Redis()
        for i in range(2):
            _admit(redis, _queue(), f"a{i}", max_tenant=2)
        assert _admit(redis, _queue(), "b0", tenant="globex", max_tenant=2) is True

    def test_a_finished_job_frees_its_slot(self) -> None:
        redis = _Redis()
        for i in range(2):
            _admit(redis, _queue(), f"j{i}", max_tenant=2)
        release(redis, "acme", "j0")
        assert _admit(redis, _queue(), "j2", max_tenant=2) is True

    def test_a_job_lost_with_its_worker_stops_counting_at_its_deadline(self) -> None:
        redis = _Redis()
        _admit(redis, _queue(), "lost", max_tenant=1, timeout=60, now=1_000.0)
        with pytest.raises(TaskAdmissionError):
            _admit(redis, _queue(), "next", max_tenant=1, now=1_100.0)
        # timeout x attempts plus the margin later, it no longer holds the slot
        assert _admit(redis, _queue(), "later", max_tenant=1, now=1_000.0 + 60 + 3601)

    def test_retries_extend_the_deadline(self) -> None:
        redis = _Redis()
        _admit(redis, _queue(), "j", max_tenant=1, timeout=100, attempts=4, now=0.0)
        with pytest.raises(TaskAdmissionError):
            _admit(redis, _queue(), "k", max_tenant=1, now=450.0)

    def test_a_call_without_a_tenant_is_not_counted(self) -> None:
        assert _admit(_Redis(), _queue(), "j", tenant=None, max_tenant=1) is False

    def test_the_depth_cap_is_checked_before_a_slot_is_taken(self) -> None:
        redis = _Redis()
        with pytest.raises(TaskAdmissionError):
            _admit(redis, _queue(count=5), "j", max_depth=5, max_tenant=5)
        assert redis.zcard("task:inflight:acme") == 0


class TestTheTrackerReleasesTheSlot:
    @pytest.fixture
    def redis(self) -> _Redis:
        return _Redis()

    @pytest.mark.parametrize(
        "status", [TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED]
    )
    def test_a_terminal_status_releases_it(
        self, redis: _Redis, status: TaskStatus
    ) -> None:
        config = TaskQueueConfig(max_tenant_inflight=2)
        tracker = TaskTracker(conn=redis)  # type: ignore[arg-type]
        _admit(redis, _queue(), "j", max_tenant=2)
        with patch("baselith.core.config.get_task_queue_config", return_value=config):
            tracker.set_status("j", TaskStatus.QUEUED, tenant_id="acme")
            assert redis.zcard("task:inflight:acme") == 1
            tracker.set_status("j", status)
        assert redis.zcard("task:inflight:acme") == 0

    @pytest.mark.parametrize(
        "status", [TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.RETRYING]
    )
    def test_a_status_that_is_not_terminal_keeps_it(
        self, redis: _Redis, status: TaskStatus
    ) -> None:
        config = TaskQueueConfig(max_tenant_inflight=2)
        tracker = TaskTracker(conn=redis)  # type: ignore[arg-type]
        _admit(redis, _queue(), "j", max_tenant=2)
        with patch("baselith.core.config.get_task_queue_config", return_value=config):
            tracker.set_status("j", TaskStatus.QUEUED, tenant_id="acme")
            tracker.set_status("j", status)
        assert redis.zcard("task:inflight:acme") == 1

    def test_with_the_cap_off_the_tracker_reads_nothing_extra(
        self, redis: _Redis
    ) -> None:
        tracker = TaskTracker(conn=redis)  # type: ignore[arg-type]
        redis.hget = MagicMock(side_effect=AssertionError("not needed"))  # type: ignore[method-assign]
        tracker.set_status("j", TaskStatus.COMPLETED, tenant_id="acme")


class TestEnqueue:
    @pytest.fixture(autouse=True)
    def _tracker(self):
        with patch("baselith.core.task_queue.scheduler.get_task_tracker") as tracker:
            yield tracker.return_value

    def _enqueue(self, queue: Any, redis: _Redis, **config: Any) -> str:
        cfg = TaskQueueConfig(redis_url="redis://x/0", **config)
        with (
            patch("baselith.core.task_queue.scheduler.get_queue", return_value=queue),
            patch("baselith.core.config.get_task_queue_config", return_value=cfg),
            patch(
                "baselith.core.task_queue.get_queue_redis_connection",
                return_value=redis,
            ),
        ):
            return TaskScheduler().enqueue(len, "x", meta={"tenant_id": "acme"})

    def test_with_the_caps_off_nothing_is_touched(self, _tracker: MagicMock) -> None:
        redis, queue = _Redis(), _queue()
        self._enqueue(queue, redis)

        assert queue.enqueue.call_args.kwargs["job_id"] is None
        assert redis.zsets == {}

    def test_a_refused_job_is_not_enqueued_and_gets_no_status(
        self, _tracker: MagicMock
    ) -> None:
        redis, queue = _Redis(), _queue(count=7)
        with pytest.raises(TaskAdmissionError):
            self._enqueue(queue, redis, max_queue_depth=7)

        queue.enqueue.assert_not_called()
        _tracker.set_status.assert_not_called()

    def test_an_admitted_job_is_enqueued_under_the_id_that_was_counted(self) -> None:
        redis, queue = _Redis(), _queue()
        self._enqueue(queue, redis, max_tenant_inflight=5)

        job_id = queue.enqueue.call_args.kwargs["job_id"]
        assert job_id in redis.zsets["task:inflight:acme"]

    def test_a_caller_chosen_id_is_the_one_counted(self) -> None:
        redis, queue = _Redis(), _queue()
        cfg = TaskQueueConfig(redis_url="redis://x/0", max_tenant_inflight=5)
        with (
            patch("baselith.core.task_queue.scheduler.get_queue", return_value=queue),
            patch("baselith.core.config.get_task_queue_config", return_value=cfg),
            patch(
                "baselith.core.task_queue.get_queue_redis_connection",
                return_value=redis,
            ),
        ):
            TaskScheduler().enqueue(len, "x", job_id="mine", meta={"tenant_id": "acme"})

        assert list(redis.zsets["task:inflight:acme"]) == ["mine"]

    def test_a_failed_enqueue_gives_the_slot_back(self) -> None:
        redis, queue = _Redis(), _queue()
        queue.enqueue.side_effect = ConnectionError("redis down")
        with pytest.raises(ConnectionError):
            self._enqueue(queue, redis, max_tenant_inflight=5)

        assert redis.zcard("task:inflight:acme") == 0

    def test_enqueue_task_carries_the_ambient_tenant_into_the_cap(self) -> None:
        redis, queue = _Redis(), _queue()
        cfg = TaskQueueConfig(redis_url="redis://x/0", max_tenant_inflight=1)
        with (
            patch("baselith.core.task_queue.scheduler.get_queue", return_value=queue),
            patch("baselith.core.config.get_task_queue_config", return_value=cfg),
            patch(
                "baselith.core.task_queue.get_queue_redis_connection",
                return_value=redis,
            ),
            patch(
                "baselith.core.task_queue.scheduler.get_current_tenant_id",
                return_value="acme",
            ),
        ):
            enqueue_task(len, "x")
            with pytest.raises(TaskAdmissionError) as refused:
                enqueue_task(len, "y")

        assert refused.value.reason == REASON_TENANT_BUSY


class TestRoute:
    @staticmethod
    def _client(monkeypatch: pytest.MonkeyPatch, error: Exception) -> TestClient:
        def refuse(query: str, cid: Any) -> str:
            raise error

        monkeypatch.setattr(async_runs_module, "_enqueue", refuse)
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[require_user] = lambda: "user"
        return TestClient(app)

    def test_a_tenant_over_its_cap_gets_429_with_retry_after(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        response = self._client(
            monkeypatch, TaskAdmissionError(REASON_TENANT_BUSY, "too many")
        ).post("/agent/async", json={"query": "x"})

        assert response.status_code == 429
        assert response.headers["retry-after"] == "5"

    def test_a_full_queue_gets_503_with_retry_after(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        response = self._client(
            monkeypatch, TaskAdmissionError(REASON_QUEUE_FULL, "full", retry_after=9)
        ).post("/agent/async", json={"query": "x"})

        assert response.status_code == 503
        assert response.headers["retry-after"] == "9"
