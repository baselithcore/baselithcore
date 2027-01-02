"""A telemetry collector that is down does not slow the queue, and is found again."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from baselith.core.bootstrap import _job_flush, worker
from baselith.core.bootstrap._job_flush import FlushMemory
from baselith.core.observability import otel

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[4]


class _Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 1000.0
        monkeypatch.setattr(_job_flush.time, "monotonic", lambda: self.now)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    return _Clock(monkeypatch)


def _down(memory: FlushMemory) -> float:
    waited = memory.timeout()
    memory.record(finished=False, waited=waited)
    return waited


def test_from_the_second_job_on_the_wait_is_short(clock: _Clock) -> None:
    memory = FlushMemory()
    assert [_down(memory) for _ in range(5)] == [3.0, 0.5, 0.5, 0.5, 0.5]


def test_one_job_a_minute_waits_the_full_time(clock: _Clock) -> None:
    """Short waits do not put it off, or a busy queue would never come to it."""
    memory = FlushMemory()
    waits = []
    for _ in range(150):
        waits.append(_down(memory))
        clock.now += 1
    assert waits.count(3.0) == 3
    assert [i for i, wait in enumerate(waits) if wait == 3.0] == [0, 60, 120]


def test_one_flush_that_ends_puts_things_as_they_were(clock: _Clock) -> None:
    memory = FlushMemory()
    _down(memory)
    memory.record(finished=True, waited=memory.timeout())
    assert memory.timeout() == 3.0


@pytest.mark.skipif(not hasattr(os, "fork"), reason="a worker needs fork")
def test_the_next_job_knows_what_the_last_one_found() -> None:
    """Each job is a process of its own, and ends without a word to the worker."""
    memory = FlushMemory()
    child = os.fork()
    if not child:
        memory.record(finished=False, waited=3.0)
        os._exit(0)
    os.waitpid(child, 0)
    assert memory.timeout() == 0.5


@pytest.fixture
def collector(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """Flushing ends while this is set, and waits for it otherwise."""
    answers = threading.Event()
    monkeypatch.setattr(otel, "shutdown_telemetry", lambda: answers.wait(10) and None)
    monkeypatch.setattr(worker, "_flush_memory", FlushMemory())
    monkeypatch.setattr(worker, "FLUSH_TIMEOUT_S", 1.0)
    monkeypatch.setattr(_job_flush, "FLUSH_TIMEOUT_DOWN_S", 0.1)
    return answers


def _job() -> float:
    begun = time.monotonic()
    with worker.job_process():
        pass
    return time.monotonic() - begun


def test_jobs_go_on_while_the_collector_is_down_and_flush_when_it_is_back(
    collector: threading.Event,
) -> None:
    down = [_job() for _ in range(4)]
    assert down[0] >= 1.0
    assert max(down[1:]) < 0.6, down

    collector.set()
    assert _job() < 0.6
    collector.clear()
    # Back to the full time: one good flush is enough to trust it again.
    assert _job() >= 1.0


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A trail that takes longer to close than a short wait for the collector."""
    written: list[str] = []

    def close() -> None:
        time.sleep(0.4)
        written.append("audit")

    monkeypatch.setattr(worker, "_close_audit_trail", close)
    return written


def test_the_audit_trail_keeps_its_time_while_the_collector_is_down(
    collector: threading.Event, audit: list[str]
) -> None:
    """A record of what happened is not telemetry: it may not be cut short."""
    for _ in range(3):
        _job()
    assert audit == ["audit"] * 3


def test_what_was_lost_is_counted_and_logged(
    collector: threading.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    logged: list[dict[str, object]] = []
    monkeypatch.setattr(worker, "_count_unsent_spans", lambda: 4)
    monkeypatch.setattr(
        worker.logger, "warning", lambda event, **kw: logged.append({"e": event, **kw})
    )
    _job()
    assert logged == [
        {
            "e": "job_flush_incomplete",
            "waiting_for": "telemetry",
            "timeout_s": 1.0,
            "spans_lost": 4,
        }
    ]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="a worker needs fork")
def test_a_job_forked_while_the_worker_logs_can_log_too() -> None:
    """A fork in the middle of a write copied the stream's lock, taken for good."""
    probe = """
        import logging, os, sys, threading, time
        from baselith.core.bootstrap.worker import job_process
        from baselith.core.observability.logging import configure_logging, get_logger
        from baselith.core.observability.logging._forked import write_nothing_while_forking

        class Slow:
            '''Standard output that is always in the middle of a write.'''
            def __init__(self):
                self.lock = threading.Lock()
            def write(self, text):
                with self.lock:
                    time.sleep(0.05)
                    return len(text)
            def flush(self):
                with self.lock:
                    pass
            def isatty(self):
                return False

        configure_logging(json_output=True, stream=Slow())
        log = get_logger("probe")
        write_nothing_while_forking()

        for _ in range(8):
            for _ in range(4):
                log.warning("from the worker")
            time.sleep(0.02)
            child = os.fork()
            if not child:
                with job_process():
                    log.warning("from the job")
                os._exit(0)
            deadline = time.monotonic() + 8
            while os.waitpid(child, os.WNOHANG) == (0, 0):
                if time.monotonic() > deadline:
                    os.kill(child, 9)
                    sys.exit("the process of the job is stuck")
                time.sleep(0.01)
    """
    result = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", textwrap.dedent(probe)],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr[-2000:]


def test_the_worker_guards_its_forks(monkeypatch: pytest.MonkeyPatch) -> None:
    guarded: list[bool] = []
    monkeypatch.setattr(
        "baselith.core.observability.logging._forked.write_nothing_while_forking",
        lambda: guarded.append(True),
    )
    for step in (
        "check_configuration",
        "_open_audit_trail",
        "_close_audit_trail",
        "check_compliance_profile",
    ):
        monkeypatch.setattr(worker, step, lambda: None)
    worker.check_worker_start()
    assert guarded == [True]
