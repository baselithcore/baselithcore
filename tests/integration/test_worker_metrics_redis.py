"""Integration test: what jobs count, and how the queue is, as Prometheus reads it.

Runs only against a reachable Redis, and only with the real-service opt-in::

    docker compose up -d redis
    BASELITH_TEST_REAL_REDIS=1 python -m pytest tests/integration/test_worker_metrics_redis.py

The worker is the shipped command, and its ``/metrics`` is read over HTTP.
"""

from __future__ import annotations

import base64
import re
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from rq import Queue, Worker

from baselith.core.task_queue.dead_letter import DeadLetterQueue
from baselith.core.task_queue.queue_stats import read_queue_stats
from tests.integration.test_worker_bootstrap_redis import (
    _command,
    host,  # noqa: F401 - a fixture
    queue,  # noqa: F401 - a fixture
    services,  # noqa: F401 - a fixture
)

pytestmark = [pytest.mark.integration]

PASSWORD = "scrape-me-and-nothing-else"
JOBS = 8


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


def _scrape(port: int, password: str = PASSWORD) -> str:
    request = urllib.request.Request(f"http://127.0.0.1:{port}/metrics")
    pair = base64.b64encode(f"metrics:{password}".encode()).decode()
    request.add_header("Authorization", f"Basic {pair}")
    with urllib.request.urlopen(request, timeout=10) as answer:  # noqa: S310 - loopback
        body: str = answer.read().decode()
        return body


def _model_calls(body: str) -> float:
    """What one job adds one to: the calls to the model."""
    found = re.search(
        r"^gen_ai_client_operation_duration_seconds_count\{.*\} (\S+)$", body, re.M
    )
    return float(found[1]) if found else 0.0


@pytest.mark.parametrize("workers", [1, 3])
def test_what_the_jobs_counted_is_what_a_scrape_reads(
    workers: int,
    queue: Queue,  # noqa: F811
    host: Path,  # noqa: F811
    services: tuple[str, list[bytes]],  # noqa: F811
) -> None:
    port = _free_port()
    directory = host / "prometheus"
    command = _command(
        host,
        queue.name,
        services[0],
        TASK_QUEUE_METRICS_PORT=str(port),
        PROMETHEUS_MULTIPROC_DIR=str(directory),
        METRICS_PASSWORD=PASSWORD,
        SECRET_KEY="k" * 64,
    )
    command["args"] = [*command["args"], "--concurrency", str(workers)]
    log = host / "worker.log"
    with log.open("w") as out:
        worker = subprocess.Popen(**command, stdout=out, stderr=subprocess.STDOUT)
    killer = threading.Timer(100, worker.kill)
    killer.start()

    def run(count: int) -> list[float]:
        """Serve ``count`` jobs, and return what the scrapes read meanwhile."""
        jobs = [
            queue.enqueue(
                "baselith.core.task_queue.jobs.agent_run.run_agent_task",
                "where is my parcel?",
                meta={"tenant_id": "acme"},
            )
            for _ in range(count)
        ]
        read = []
        while any(job.get_status() not in ("finished", "failed") for job in jobs):
            assert worker.poll() is None, log.read_text()[-4000:]
            read.append(_model_calls(_scrape(port)))
            time.sleep(0.1)
        assert {job.get_status() for job in jobs} == {"finished"}
        return read

    def settled() -> int:
        """Wait for the last processes to be folded; return how many files there are."""
        counts = [len(list(directory.glob("*.db")))]
        while len(counts) < 5 or len(set(counts[-5:])) > 1:
            time.sleep(0.2)
            counts.append(len(list(directory.glob("*.db"))))
        return counts[-1]

    try:
        while True:
            assert worker.poll() is None, log.read_text()[-4000:]
            try:
                _scrape(port)
                break
            except urllib.error.URLError:
                time.sleep(0.1)
        with pytest.raises(urllib.error.HTTPError) as refused:
            _scrape(port, password="wrong")
        assert refused.value.code == 401

        first = run(JOBS)
        files = settled()
        assert _model_calls(_scrape(port)) == JOBS, log.read_text()[-4000:]
        second = run(JOBS)
        assert settled() <= files
        assert _model_calls(_scrape(port)) == 2 * JOBS
        # A counter that went back, even once, reads as a restart.
        assert first + second == sorted(first + second)
    finally:
        worker.send_signal(signal.SIGTERM)
        worker.wait(30)
        killer.cancel()


def test_the_state_of_a_queue_is_read_from_rqs_own_keys(queue: Queue) -> None:  # noqa: F811
    connection = queue.connection
    letters = DeadLetterQueue(connection)
    before = read_queue_stats(connection, [queue.name])[1]

    stats, _ = read_queue_stats(connection, [queue.name])
    assert (stats[queue.name].depth, stats[queue.name].workers) == (0, 0)
    assert stats[queue.name].oldest_age_seconds == 0

    oldest = queue.enqueue("time.sleep", 0)
    queue.enqueue("time.sleep", 0)
    since = datetime.now(UTC) - timedelta(minutes=12)
    connection.hset(oldest.key, "enqueued_at", since.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    worker = Worker([queue], connection=connection)
    worker.register_birth()
    letters.record(oldest, "no parcel")
    try:
        stats, dead = read_queue_stats(connection, [queue.name])
        assert (stats[queue.name].depth, stats[queue.name].workers) == (2, 1)
        assert stats[queue.name].oldest_age_seconds == pytest.approx(720, abs=10)
        assert dead == before + 1

        # A worker that was killed: its heartbeat ran out, and nobody signed it off.
        connection.delete(worker.key)
        assert read_queue_stats(connection, [queue.name])[0][queue.name].workers == 0
    finally:
        worker.teardown()
        letters.purge(oldest.id)
        connection.srem(f"rq:workers:{queue.name}", worker.key)
