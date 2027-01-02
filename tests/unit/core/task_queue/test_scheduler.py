from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from rq import Retry
from rq.job import Job, JobStatus

from baselith.core.config.task_queue import TaskQueueConfig
from baselith.core.task_queue.scheduler import (
    TaskScheduler,
    enqueue_task,
    get_task_scheduler,
    schedule_task,
)
from baselith.core.task_queue.status import TaskStatus


@pytest.fixture
def mock_queue():
    queue = MagicMock()
    job = MagicMock(spec=Job)
    job.id = "test-job-id"
    job.get_status.return_value = JobStatus.QUEUED
    queue.enqueue.return_value = job
    queue.enqueue_at.return_value = job
    return queue


@pytest.fixture
def mock_get_queue(mock_queue):
    with patch(
        "baselith.core.task_queue.scheduler.get_queue", return_value=mock_queue
    ) as mock:
        yield mock


@pytest.fixture(autouse=True)
def mock_task_tracker():
    """Stub the task tracker for every test in this module.

    ``TaskScheduler.enqueue``/``enqueue_at`` call ``get_task_tracker()``, which
    lazily opens a **real** Redis connection to record the job's initial status.
    A unit test that forgot this fixture therefore did not fail on its own
    assertion — it failed with ``ConnectionError: Error 61 connecting to
    localhost:6379`` on any machine without a local Redis, while passing in CI
    where one happens to run. Autouse so the trap cannot be re-armed by adding a
    test; tests that assert on the tracker still request it by name.
    """
    with patch("baselith.core.task_queue.scheduler.get_task_tracker") as mock:
        yield mock.return_value


@pytest.fixture
def mock_config():
    config = TaskQueueConfig(
        redis_url="redis://localhost:6379/0",
        default_retry_count=3,
        job_timeout=3600,
        result_ttl=500,
        failure_ttl=1000,
    )
    # Patch the function in baselith.core.config because it is imported inside the method
    with patch("baselith.core.config.get_task_queue_config", return_value=config):
        yield config


@pytest.fixture
def scheduler():
    return TaskScheduler()


def dummy_task(x, y):
    return x + y


class TestTaskScheduler:
    def test_singleton(self):
        s1 = get_task_scheduler()
        s2 = get_task_scheduler()
        assert s1 is s2

    def test_enqueue_defaults(
        self, scheduler, mock_get_queue, mock_task_tracker, mock_config
    ):
        job_id = scheduler.enqueue(dummy_task, 1, 2)

        assert job_id == "test-job-id"

        # Verify get_queue called with default
        mock_get_queue.assert_called_with("default")

        # Verify queue.enqueue called with correct config defaults
        mock_get_queue.return_value.enqueue.assert_called_once()
        call_args = mock_get_queue.return_value.enqueue.call_args
        assert call_args[0][0] == dummy_task
        assert call_args[0][1:] == (1, 2)
        assert call_args[1]["job_timeout"] == mock_config.job_timeout
        retry_arg = call_args[1]["retry"]
        assert isinstance(retry_arg, Retry)
        assert retry_arg.max == mock_config.default_retry_count

        # Verify tracker updated
        mock_task_tracker.set_status.assert_called_with(
            "test-job-id",
            TaskStatus.QUEUED,
            message="Queued in default",
            tenant_id="default",
            principal=None,
        )

    def test_enqueue_custom_params(
        self, scheduler, mock_get_queue, mock_task_tracker, mock_config
    ):
        custom_timeout = 100
        custom_retry = 5

        scheduler.enqueue(
            dummy_task,
            queue_name="high_priority",
            job_timeout=custom_timeout,
            retry_count=custom_retry,
        )

        mock_get_queue.assert_called_with("high_priority")

        call_args = mock_get_queue.return_value.enqueue.call_args
        assert call_args[1]["job_timeout"] == custom_timeout
        retry_arg = call_args[1]["retry"]
        assert isinstance(retry_arg, Retry)
        assert retry_arg.max == custom_retry

    def test_enqueue_at(self, scheduler, mock_get_queue, mock_task_tracker):
        scheduled_time = datetime.now(UTC) + timedelta(hours=1)

        job_id = scheduler.enqueue_at(
            dummy_task, scheduled_time, 1, 2, queue_name="scheduled"
        )

        assert job_id == "test-job-id"
        mock_get_queue.assert_called_with("scheduled")

        # Verify enqueue_at called, WITH the configured defaults: RQ's own
        # 180s default timeout used to apply to scheduled jobs only, which is
        # what killed self-rescheduling chains mid-run.
        call = mock_get_queue.return_value.enqueue_at.call_args
        assert call[0] == (scheduled_time, dummy_task, 1, 2)
        from baselith.core.config import get_task_queue_config

        config = get_task_queue_config()
        assert call[1]["job_timeout"] == config.job_timeout
        assert call[1]["result_ttl"] == config.result_ttl
        assert call[1]["failure_ttl"] == config.failure_ttl

        # Verify tracker
        mock_task_tracker.set_status.assert_called()
        assert mock_task_tracker.set_status.call_args[0][1] == TaskStatus.PENDING

    def test_enqueue_in(self, scheduler, mock_get_queue):
        with patch.object(scheduler, "enqueue_at") as mock_enqueue_at:
            mock_enqueue_at.return_value = "delegated-id"

            job_id = scheduler.enqueue_in(dummy_task, 60, 1, 2)

            assert job_id == "delegated-id"
            mock_enqueue_at.assert_called_once()
            call_args = mock_enqueue_at.call_args
            assert call_args[0][0] == dummy_task
            # Check time is roughly now + 60s
            assert isinstance(call_args[0][1], datetime)

    def test_cancel_job_success(self, scheduler, mock_task_tracker):
        # Patch baselith.core.task_queue.get_queue_redis_connection because it works via import inside method
        with patch("baselith.core.task_queue.get_queue_redis_connection"):
            with patch("rq.job.Job.fetch") as mock_fetch:
                mock_job = MagicMock()
                mock_fetch.return_value = mock_job

                result = scheduler.cancel_job("job-123")

                assert result is True
                mock_job.cancel.assert_called_once()
                mock_task_tracker.set_status.assert_called_with(
                    "job-123", TaskStatus.CANCELLED, message="Cancelled by user"
                )

    def test_cancel_job_failure(self, scheduler):
        with patch("baselith.core.task_queue.get_queue_redis_connection"):
            with patch("rq.job.Job.fetch", side_effect=Exception("Job not found")):
                result = scheduler.cancel_job("job-123")
                assert result is False

    def test_get_job_success(self, scheduler):
        with patch("baselith.core.task_queue.get_queue_redis_connection"):
            with patch("rq.job.Job.fetch") as mock_fetch:
                mock_job = MagicMock()
                mock_job.id = "job-123"
                mock_job.get_status.return_value = "started"
                mock_job.func_name = "func"
                mock_job.result = "test-result"

                # Mock datetimes
                now = datetime.now(UTC)
                mock_job.created_at = now
                mock_job.enqueued_at = now
                mock_job.started_at = now
                mock_job.ended_at = now

                mock_fetch.return_value = mock_job

                info = scheduler.get_job("job-123")

                assert info is not None
                assert info["id"] == "job-123"
                assert info["status"] == "started"
                assert info["result"] == "test-result"

    def test_get_job_failure(self, scheduler):
        with patch("baselith.core.task_queue.get_queue_redis_connection"):
            with patch("rq.job.Job.fetch", side_effect=Exception("doh")):
                info = scheduler.get_job("job-123")
                assert info is None

    def test_global_enqueue_task(self, mock_get_queue, mock_task_tracker, mock_config):
        with patch(
            "baselith.core.task_queue.scheduler.get_current_tenant_id",
            return_value="tenant-123",
        ):
            enqueue_task(dummy_task, 1, 2, queue="documents", meta={"foo": "bar"})

            mock_get_queue.assert_called_with("documents")
            call_args = mock_get_queue.return_value.enqueue.call_args

            # Verify tenant ID injected into meta
            meta = call_args[1]["meta"]
            assert meta["tenant_id"] == "tenant-123"
            assert meta["foo"] == "bar"

    def test_global_schedule_task(self, mock_get_queue, mock_task_tracker):
        with patch.object(TaskScheduler, "enqueue_in") as mock_enqueue_in:
            schedule_task(dummy_task, 60, 1, 2)
            mock_enqueue_in.assert_called_once()


class TestScheduledJobTimeouts:
    """Scheduled jobs must not silently inherit RQ's 180-second default.

    Regression: `enqueue()` applied `config.job_timeout` while `enqueue_at()`
    passed nothing, so a self-rescheduling chain ran once with the configured
    budget and then died with
    `rq.timeouts.JobTimeoutException: Task exceeded maximum timeout value
    (180 seconds)` on every subsequent run.
    """

    def test_enqueue_in_forwards_an_explicit_timeout(self, scheduler, mock_get_queue):
        scheduler.enqueue_in(dummy_task, 5, "arg", job_timeout=900)

        call = mock_get_queue.return_value.enqueue_at.call_args
        assert call[1]["job_timeout"] == 900

    def test_enqueue_in_defaults_match_enqueue(self, scheduler, mock_get_queue):
        from baselith.core.config import get_task_queue_config

        config = get_task_queue_config()

        scheduler.enqueue(dummy_task, "arg")
        immediate = mock_get_queue.return_value.enqueue.call_args[1]["job_timeout"]

        scheduler.enqueue_in(dummy_task, 5, "arg")
        scheduled = mock_get_queue.return_value.enqueue_at.call_args[1]["job_timeout"]

        assert immediate == scheduled == config.job_timeout


class TestAmbientJobMetadata:
    """A queued job must carry the context of whoever enqueued it.

    Without this the same plugin behaves differently in the background than it
    does under a request: a worker hosts no plugins, so the per-plugin LLM
    policy resolver does not exist there and the pin silently reverts to the
    deployment default.
    """

    def _bind(self, monkeypatch, plugin="world_sim", policy=("ollama", "llama3.2")):
        from baselith.core.services.llm.policy import PluginLLMPolicy
        from baselith.core.task_queue import scheduler as sched

        monkeypatch.setattr(
            "baselith.core.context.get_current_plugin", lambda: plugin, raising=False
        )
        monkeypatch.setattr(
            "baselith.core.context.get_current_tenant_id", lambda: "acme", raising=False
        )
        monkeypatch.setattr(
            "baselith.core.services.llm.policy.resolve_active_llm_policy",
            lambda: PluginLLMPolicy(*policy) if policy else None,
        )
        return sched

    def test_enqueue_stamps_plugin_tenant_and_policy(
        self, monkeypatch, scheduler, mock_get_queue
    ):
        self._bind(monkeypatch)

        scheduler.enqueue(dummy_task, "arg")

        meta = mock_get_queue.return_value.enqueue.call_args[1]["meta"]
        assert meta["plugin"] == "world_sim"
        assert meta["tenant_id"] == "acme"
        assert meta["llm_policy"] == {"provider": "ollama", "model": "llama3.2"}

    def test_scheduled_jobs_carry_it_too(self, monkeypatch, scheduler, mock_get_queue):
        """The tick chain re-enqueues itself with a delay — it must not lose the pin."""
        self._bind(monkeypatch)

        scheduler.enqueue_in(dummy_task, 5, "arg")

        meta = mock_get_queue.return_value.enqueue_at.call_args[1]["meta"]
        assert meta["plugin"] == "world_sim"
        assert meta["llm_policy"]["provider"] == "ollama"

    def test_explicit_meta_wins(self, monkeypatch, scheduler, mock_get_queue):
        self._bind(monkeypatch)

        scheduler.enqueue(dummy_task, meta={"tenant_id": "explicit"})

        meta = mock_get_queue.return_value.enqueue.call_args[1]["meta"]
        assert meta["tenant_id"] == "explicit"
        assert meta["plugin"] == "world_sim"

    def test_unattributed_calls_stamp_nothing_extra(
        self, monkeypatch, scheduler, mock_get_queue
    ):
        self._bind(monkeypatch, plugin=None, policy=None)

        scheduler.enqueue(dummy_task)

        meta = mock_get_queue.return_value.enqueue.call_args[1]["meta"]
        assert "plugin" not in meta and "llm_policy" not in meta
