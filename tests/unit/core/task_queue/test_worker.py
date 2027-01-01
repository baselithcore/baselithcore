"""
Tests for task queue worker instantiation and configuration.
"""

from unittest.mock import MagicMock, patch

import pytest

from baselith.core.config.task_queue import TaskQueueConfig
from baselith.core.task_queue.worker import start_worker

# Skip module if optional dependency not installed
pytest.importorskip("rq")


class TestWorkerModule:
    """Tests for baselith.core.task_queue.worker module."""

    @patch("baselith.core.task_queue.worker.Redis")
    @patch("baselith.core.task_queue.worker.Queue")
    @patch("baselith.core.task_queue.worker.TenantAwareWorker")
    @patch("baselith.core.task_queue.worker.get_task_queue_config")
    def test_start_worker(
        self, mock_get_config, mock_worker_cls, mock_queue_cls, mock_redis
    ):
        """Test start_worker initializes Redis, Connection and Worker correctly with config."""
        # Setup mocks
        mock_config = TaskQueueConfig(
            redis_url="redis://test-redis:6379/1",
            queues=["test_queue_1", "test_queue_2"],
        )
        mock_get_config.return_value = mock_config

        mock_conn_instance = MagicMock()
        mock_redis.from_url.return_value = mock_conn_instance

        mock_queue_instance = MagicMock()
        mock_queue_cls.return_value = mock_queue_instance

        mock_worker_instance = MagicMock()
        mock_worker_cls.return_value = mock_worker_instance

        # Execute
        start_worker()

        # Verify Redis connection created with config URL and a bounded
        # connect; socket_timeout is left to RQ (dequeue_timeout + 10) so
        # the blocking dequeue is never cut short.
        mock_redis.from_url.assert_called_once()
        url_args, url_kwargs = mock_redis.from_url.call_args
        assert url_args == ("redis://test-redis:6379/1",)
        assert (
            url_kwargs["socket_connect_timeout"] == mock_config.socket_connect_timeout
        )
        assert "socket_timeout" not in url_kwargs

        # Verify Queues created with connection
        assert mock_queue_cls.call_count == 2
        mock_queue_cls.assert_any_call("test_queue_1", connection=mock_conn_instance)
        mock_queue_cls.assert_any_call("test_queue_2", connection=mock_conn_instance)

        # Verify Worker initialized with queues list and connection
        mock_worker_cls.assert_called_once()
        args, kwargs = mock_worker_cls.call_args

        # args[0] should be a list of queues
        assert isinstance(args[0], list)
        assert len(args[0]) == 2

        # Verify connection passed to Worker
        assert kwargs["connection"] == mock_conn_instance

        # Verify worker.work() called
        mock_worker_instance.work.assert_called_once()


class TestSchedulerAndConcurrency:
    """The two properties that make delayed jobs actually run."""

    @patch("baselith.core.task_queue.worker.Redis")
    @patch("baselith.core.task_queue.worker.Queue")
    @patch("baselith.core.task_queue.worker.TenantAwareWorker")
    @patch("baselith.core.task_queue.worker.get_task_queue_config")
    def test_worker_runs_with_scheduler(
        self, mock_get_config, mock_worker_cls, mock_queue_cls, mock_redis
    ):
        """A worker without the scheduler silently never runs delayed jobs."""
        mock_get_config.return_value = TaskQueueConfig(
            redis_url="redis://test:6379/2", queues=["default"]
        )
        worker = MagicMock()
        mock_worker_cls.return_value = worker

        start_worker()

        worker.work.assert_called_once_with(with_scheduler=True)

    @patch("baselith.core.task_queue.worker.Redis")
    @patch("baselith.core.task_queue.worker.Queue")
    @patch("baselith.core.task_queue.worker.TenantAwareWorker")
    def test_build_worker_registers_dead_letter_handler(
        self, mock_worker_cls, mock_queue_cls, mock_redis
    ):
        from baselith.core.task_queue.dead_letter import (
            dead_letter_handler,
            job_killed_handler,
        )
        from baselith.core.task_queue.worker import build_worker

        build_worker(["default"], MagicMock())

        _args, kwargs = mock_worker_cls.call_args
        assert kwargs["exception_handlers"] == [dead_letter_handler]
        assert kwargs["work_horse_killed_handler"] is job_killed_handler
        # A description can quote the arguments: it stays out of the log.
        assert kwargs["log_job_description"] is False

    @patch("baselith.core.task_queue.worker.Process")
    @patch("baselith.core.task_queue.worker.WorkerSupervisor")
    @patch("baselith.core.task_queue.worker.get_task_queue_config")
    def test_concurrency_runs_a_supervisor_over_n_children(
        self, mock_get_config, mock_supervisor, mock_process
    ):
        """`--concurrency N` must actually run N workers, not just print N."""
        mock_get_config.return_value = TaskQueueConfig(
            redis_url="redis://test:6379/2", queues=["default"]
        )

        start_worker(concurrency=3)

        args, kwargs = mock_supervisor.call_args
        spawn, count = args
        assert count == 3
        mock_supervisor.return_value.run.assert_called_once()
        spawn()
        _p_args, p_kwargs = mock_process.call_args
        assert p_kwargs["args"] == ("redis://test:6379/2", ["default"], True)
        assert p_kwargs["daemon"] is False

    @patch("baselith.core.task_queue.worker.Process")
    @patch("baselith.core.task_queue.worker.Redis")
    @patch("baselith.core.task_queue.worker.Queue")
    @patch("baselith.core.task_queue.worker.TenantAwareWorker")
    @patch("baselith.core.task_queue.worker.get_task_queue_config")
    def test_single_worker_spawns_no_children(
        self, mock_get_config, mock_worker_cls, mock_queue_cls, mock_redis, mock_process
    ):
        mock_get_config.return_value = TaskQueueConfig(
            redis_url="redis://test:6379/2", queues=["default"]
        )
        mock_worker_cls.return_value = MagicMock()

        start_worker(concurrency=1)

        mock_process.assert_not_called()


class TestQueueUrlResolution:
    """Producers and consumers must resolve the same Redis database."""

    def test_producer_and_consumer_agree(self, monkeypatch):
        """Enqueueing where no worker listens is a silent, total failure."""
        import baselith.core.task_queue as tq

        cfg = TaskQueueConfig(queue_redis_url="redis://queue-host:6379/7")
        monkeypatch.setattr(tq, "get_task_queue_config", lambda: cfg)
        monkeypatch.setattr(tq, "_redis_conn", None)

        captured: dict[str, str] = {}

        def fake_from_url(url, **_kwargs):
            captured["url"] = url
            return MagicMock()

        import redis

        monkeypatch.setattr(redis.BlockingConnectionPool, "from_url", fake_from_url)
        tq.get_queue_redis_connection()

        # The consumer side (baselith.core.task_queue.worker) resolves via get_redis_url().
        assert captured["url"] == cfg.get_redis_url() == "redis://queue-host:6379/7"


class TestJobContextRestoration:
    """A worker must run a job under the identity it was enqueued with."""

    def _job(self, meta):
        job = MagicMock()
        job.meta = meta
        return job

    def _run_and_capture(self, monkeypatch, meta):
        """Run perform_job with a stubbed super() and capture ambient context."""
        from baselith.core.context import get_current_plugin, get_current_tenant_id
        from baselith.core.services.llm.policy import get_bound_llm_policy
        from baselith.core.task_queue.worker import TenantAwareWorker

        seen: dict[str, object] = {}

        def _inner(self, job, queue):
            seen["tenant"] = get_current_tenant_id()
            seen["plugin"] = get_current_plugin()
            seen["policy"] = get_bound_llm_policy()
            return "done"

        monkeypatch.setattr("rq.worker.Worker.perform_job", _inner)
        worker = TenantAwareWorker.__new__(TenantAwareWorker)
        result = TenantAwareWorker.perform_job(worker, self._job(meta), MagicMock())
        return result, seen

    def test_plugin_and_policy_are_restored(self, monkeypatch):
        result, seen = self._run_and_capture(
            monkeypatch,
            {
                "tenant_id": "acme",
                "plugin": "world_sim",
                "llm_policy": {"provider": "ollama", "model": "llama3.2"},
            },
        )

        assert result == "done"
        assert seen["tenant"] == "acme"
        assert seen["plugin"] == "world_sim"
        assert seen["policy"].provider == "ollama"
        assert seen["policy"].model == "llama3.2"

    def test_context_is_cleared_after_the_job(self, monkeypatch):
        from baselith.core.context import get_current_plugin
        from baselith.core.services.llm.policy import get_bound_llm_policy

        self._run_and_capture(
            monkeypatch,
            {"plugin": "world_sim", "llm_policy": {"provider": "openai"}},
        )

        assert get_current_plugin() is None
        assert get_bound_llm_policy() is None

    def test_the_principal_of_the_enqueuer_is_restored_and_released(self, monkeypatch):
        from baselith.core.auth import current_principal
        from baselith.core.task_queue.worker import TenantAwareWorker

        seen: dict[str, object] = {}

        def _inner(self, job, queue):
            seen["principal"] = current_principal()
            return "done"

        monkeypatch.setattr("rq.worker.Worker.perform_job", _inner)
        meta = {
            "principal": {
                "user_id": "alice",
                "client_id": "agent-7",
                "scopes": ["users.read"],
            }
        }

        TenantAwareWorker.perform_job(
            TenantAwareWorker.__new__(TenantAwareWorker), self._job(meta), MagicMock()
        )

        principal = seen["principal"]
        assert principal is not None
        assert principal.client_id == "agent-7" and principal.delegated is True
        assert principal.scopes == frozenset({"users.read"})
        assert current_principal() is None  # released with the job

    def test_a_job_with_no_principal_binds_none(self, monkeypatch):
        from baselith.core.auth import current_principal

        seen: dict[str, object] = {}

        def _inner(self, job, queue):
            seen["principal"] = current_principal()
            return "done"

        monkeypatch.setattr("rq.worker.Worker.perform_job", _inner)
        from baselith.core.task_queue.worker import TenantAwareWorker

        TenantAwareWorker.perform_job(
            TenantAwareWorker.__new__(TenantAwareWorker), self._job({}), MagicMock()
        )

        assert seen["principal"] is None

    def test_unattributed_job_binds_nothing(self, monkeypatch):
        _result, seen = self._run_and_capture(monkeypatch, {})

        assert seen["plugin"] is None
        assert seen["policy"] is None
