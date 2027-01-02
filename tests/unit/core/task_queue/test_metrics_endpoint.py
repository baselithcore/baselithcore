"""``/metrics`` of a worker: who may read it, when it is there, and that it can fork.

In subprocesses: the endpoint needs ``prometheus_client`` in multiprocess mode, which
is chosen when it is first imported. The chain from a job to this endpoint, on a real
Redis, is in ``tests/integration/test_worker_metrics_redis.py``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from baselith.core.task_queue import metrics_endpoint, worker

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(not hasattr(os, "fork"), reason="a worker needs fork"),
]

REPO_ROOT = Path(__file__).resolve().parents[4]

PRELUDE = """
import base64, os, socket, sys, threading, time, urllib.error, urllib.request
from prometheus_client import Counter
from baselith.core.task_queue import metrics_endpoint
from baselith.core.task_queue.metrics_endpoint import serve_worker_metrics

COUNTED = Counter("counted", "d")

def get(port, path="/metrics", user="metrics", password=None, scheme="Basic"):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
    if password is not None:
        pair = base64.b64encode(f"{user}:{password}".encode()).decode()
        request.add_header("Authorization", f"{scheme} {pair}")
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:
            return answer.status, answer.read().decode()
    except urllib.error.HTTPError as refused:
        return refused.code, ""
"""


def _free_port() -> int:
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


def _run(directory: Path, script: str, **env: str | None) -> str:
    """Run ``script`` as a worker with the endpoint configured; return its output."""
    settings: dict[str, str | None] = {
        "PROMETHEUS_MULTIPROC_DIR": str(directory / "prometheus"),
        "TASK_QUEUE_METRICS_PORT": str(_free_port()),
        "METRICS_PASSWORD": "scrape-me",
        "METRICS_AUTH_REQUIRED": "true",
        "ADMIN_PASS": "the-admin-password",
        "AUTH_REQUIRED": "true",
        "SECRET_KEY": "k" * 64,
        "APP_ENV": "development",
        "PYTHONPATH": str(REPO_ROOT),
        "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES",
        **env,
    }
    done = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", PRELUDE + textwrap.dedent(script)],
        capture_output=True,
        text=True,
        timeout=90,
        cwd=directory,
        env={k: v for k, v in {**os.environ, **settings}.items() if v is not None},
    )
    assert done.returncode == 0, (done.stdout + done.stderr)[-4000:]
    return done.stdout + done.stderr


def test_only_the_scrape_credential_reads_it(tmp_path: Path) -> None:
    _run(
        tmp_path,
        """
        port = serve_worker_metrics()
        COUNTED.inc(3)
        assert get(port)[0] == 401
        assert get(port, password="wrong")[0] == 401
        assert get(port, user="wrong", password="scrape-me")[0] == 401
        assert get(port, user="admin", password="the-admin-password")[0] == 401
        assert get(port, password="scrape-me", scheme="Bearer")[0] == 401
        status, body = get(port, password="scrape-me")
        assert status == 200 and "counted_total 3.0" in body, body
        assert get(port, path="/", password="scrape-me")[0] == 404
        """,
    )


def test_without_a_password_every_scrape_is_refused_and_the_log_says_so(
    tmp_path: Path,
) -> None:
    out = _run(
        tmp_path,
        """
        port = serve_worker_metrics()
        assert get(port)[0] == 401
        assert get(port, password="")[0] == 401
        """,
        METRICS_PASSWORD=None,
    )
    assert "worker_metrics_locked" in out


def test_it_is_open_where_the_operator_opened_metrics(tmp_path: Path) -> None:
    _run(
        tmp_path,
        "assert get(serve_worker_metrics())[0] == 200",
        METRICS_AUTH_REQUIRED="false",
    )


def test_no_port_is_opened_by_default(tmp_path: Path) -> None:
    _run(
        tmp_path,
        """
        assert serve_worker_metrics() is None
        assert metrics_endpoint._server is None
        """,
        TASK_QUEUE_METRICS_PORT=None,
    )


def test_it_says_what_is_missing_and_the_worker_goes_on(tmp_path: Path) -> None:
    out = _run(
        tmp_path,
        "assert serve_worker_metrics() is None",
        PROMETHEUS_MULTIPROC_DIR=None,
    )
    assert "worker_metrics_not_served" in out
    assert "PROMETHEUS_MULTIPROC_DIR" in out


def test_a_port_in_use_does_not_stop_the_worker_or_touch_the_other_ones_files(
    tmp_path: Path,
) -> None:
    out = _run(
        tmp_path,
        """
        from pathlib import Path
        taken = socket.socket()
        taken.bind(("", int(os.environ["TASK_QUEUE_METRICS_PORT"])))
        taken.listen()
        theirs = Path(os.environ["PROMETHEUS_MULTIPROC_DIR"]) / "counter_999999.db"
        theirs.touch()
        assert serve_worker_metrics() is None
        assert theirs.exists()
        """,
    )
    assert "worker_metrics_not_served" in out


def test_a_process_forked_during_a_scrape_can_still_work(tmp_path: Path) -> None:
    """The lock a scrape holds must not be copied into the process of a job."""
    _run(
        tmp_path,
        """
        import threading
        port = serve_worker_metrics()
        inside = threading.Event()
        render = metrics_endpoint._render

        def slow(*args):
            inside.set()
            time.sleep(0.3)
            return render(*args)

        metrics_endpoint._render = slow
        scrape = threading.Thread(target=get, args=(port,), kwargs={"password": "scrape-me"})
        scrape.start()
        assert inside.wait(10)
        child = os.fork()
        if not child:
            free = metrics_endpoint._gate.acquire(timeout=5)
            os._exit(0 if free and metrics_endpoint._server is None else 1)
        assert os.waitpid(child, 0)[1] == 0
        scrape.join()
        assert get(port, password="scrape-me")[0] == 200
        """,
    )


def test_a_job_that_outlives_the_worker_does_not_keep_the_port(tmp_path: Path) -> None:
    _run(
        tmp_path,
        """
        port = serve_worker_metrics()
        child = os.fork()
        if not child:
            time.sleep(30)
            os._exit(0)
        try:
            metrics_endpoint._server.shutdown()
            metrics_endpoint._server.server_close()
            try:
                get(port, password="scrape-me")
            except urllib.error.URLError as gone:
                assert isinstance(gone.reason, ConnectionRefusedError), gone
            else:
                raise AssertionError("somebody still has the port")
        finally:
            os.kill(child, 9)
            os.waitpid(child, 0)
        """,
    )


@pytest.mark.parametrize("workers", [1, 3])
def test_the_process_that_stays_serves_it(
    workers: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once, before any job: in the worker, or in the supervisor of several."""
    steps: list[str] = []
    monkeypatch.setattr(
        metrics_endpoint, "serve_worker_metrics", lambda: steps.append("serve")
    )
    monkeypatch.setattr(worker, "_connect", MagicMock())
    monkeypatch.setattr(
        worker,
        "build_worker",
        lambda *_: MagicMock(work=lambda **_: steps.append("work")),
    )
    monkeypatch.setattr(
        worker,
        "WorkerSupervisor",
        lambda *_, **__: MagicMock(run=lambda: steps.append("work")),
    )
    monkeypatch.setattr("baselith.core.bootstrap.worker.prepare_worker", MagicMock())
    monkeypatch.setattr(
        "baselith.core.bootstrap.worker.check_worker_start", MagicMock()
    )

    worker.start_worker(concurrency=workers)

    assert steps == ["serve", "work"]


@pytest.mark.parametrize("error", [None, RuntimeError("the worker was stopped")])
def test_the_files_of_a_job_are_folded_when_it_ends(
    error: Exception | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps: list[str] = []

    def execute(*_: object) -> None:
        steps.append("job")
        if error is not None:
            raise error

    monkeypatch.setattr(worker.Worker, "execute_job", execute)
    monkeypatch.setattr(
        "baselith.core.observability._multiproc_compact.compact_finished_jobs",
        lambda: steps.append("fold"),
    )
    running = object.__new__(worker.TenantAwareWorker)

    try:
        running.execute_job(MagicMock(), MagicMock())
    except RuntimeError as raised:
        assert raised is error

    assert steps == ["job", "fold"]
