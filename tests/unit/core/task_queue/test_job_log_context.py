"""Every line a job logs names its tenant, the job and its run, and no other job's.

The lines are read where an operator reads them: out of the real pipeline, which
formats on a thread of its own.
"""

from __future__ import annotations

import io
import json
import logging
import types
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import patch

import pytest
import structlog
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from rq import Worker

from baselith.core.bootstrap import worker as bootstrap
from baselith.core.observability import logging as log_mod
from baselith.core.observability import otel
from baselith.core.observability.logging import (
    add_context,
    bind_context,
    configure_logging,
    get_logger,
)
from baselith.core.observability.otel_log_records import to_otel_shape
from baselith.core.task_queue.jobs.agent_run import agent_job_run_id
from baselith.core.task_queue.worker import TenantAwareWorker

pytestmark = [pytest.mark.unit]

AGENT_JOB = "baselith.core.task_queue.jobs.agent_run.run_agent_task"


@pytest.fixture
def lines() -> Iterator[Callable[[], list[dict[str, Any]]]]:
    """Configure the real JSON pipeline into a buffer, then restore everything."""
    root = logging.getLogger()
    saved = root.handlers[:], root.level, logging.getLogRecordFactory()
    saved_structlog = structlog.get_config()
    buffer = io.StringIO()
    configure_logging(level="DEBUG", json_output=True, stream=buffer)

    def _read() -> list[dict[str, Any]]:
        log_mod._stop_log_listener()  # drains the queue
        return [json.loads(line) for line in buffer.getvalue().splitlines()]

    try:
        yield _read
    finally:
        log_mod._stop_log_listener()
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
        logging.setLogRecordFactory(saved[2])
        structlog.configure(**saved_structlog)
        log_mod._foreign_pre_chain = None


@pytest.fixture(params=[True, False], ids=["telemetry on", "telemetry off"])
def telemetry(request: Any, monkeypatch: pytest.MonkeyPatch) -> bool:
    if request.param:
        provider = TracerProvider()
        monkeypatch.setattr(
            trace, "get_tracer", lambda *a, **k: provider.get_tracer("t")
        )
    return bool(request.param)


def _perform(
    work: Callable[[], Any], *, job_id: str, tenant: str, func: str = AGENT_JOB
) -> None:
    """Run ``work`` as the body of a job, in this process."""
    worker = object.__new__(TenantAwareWorker)
    job = types.SimpleNamespace(
        id=job_id, func_name=func, origin="q", meta={"tenant_id": tenant}
    )
    with patch.object(Worker, "perform_job", side_effect=lambda *a, **k: work()):
        worker.perform_job(job, types.SimpleNamespace(name="q"))


def _named(line: dict[str, Any]) -> tuple[Any, Any, Any]:
    return line.get("tenant_id"), line.get("job_id"), line.get("run_id")


def _log_from_everywhere() -> None:
    get_logger("baselith.core.example").info("core line")
    get_logger("courier").warning("plugin line")
    logging.getLogger("some_library").warning("library line")


def test_every_logger_names_the_job(lines, telemetry) -> None:
    _perform(_log_from_everywhere, job_id="j1", tenant="acme")
    written = lines()
    assert [line["event"] for line in written] == [
        "core line",
        "plugin line",
        "library line",
    ]
    assert {_named(line) for line in written} == {
        ("acme", "j1", agent_job_run_id("j1"))
    }
    assert all(("trace_id" in line) is telemetry for line in written)


def test_a_job_that_is_not_a_run_names_none(lines) -> None:
    _perform(_log_from_everywhere, job_id="j1", tenant="acme", func="pkg.mod.fn")
    assert {_named(line) for line in lines()} == {("acme", "j1", None)}


def test_nothing_is_left_for_the_next_job(lines) -> None:
    def _adds_and_raises() -> None:
        add_context(customer="Mario Rossi")
        get_logger("courier").info("first")
        raise RuntimeError("boom")

    with bind_context(worker="w1"):
        with pytest.raises(RuntimeError):
            _perform(_adds_and_raises, job_id="j1", tenant="acme")
        get_logger("rq.worker").info("between")
        _perform(
            lambda: logging.getLogger("lib").warning("second"),
            job_id="j2",
            tenant="globex",
            func="pkg.mod.fn",
        )

    first, between, second = lines()
    assert first["customer"] == "Mario Rossi"
    assert _named(between) == (None, None, None)
    assert between["worker"] == "w1"  # what was bound before is back
    assert _named(second) == ("globex", "j2", None)
    assert "customer" not in between and "customer" not in second


def test_what_is_logged_while_the_process_winds_up_names_the_job(
    lines, monkeypatch
) -> None:
    """Telemetry is shut down in a thread of its own."""
    monkeypatch.setattr(bootstrap, "_telemetry_enabled", lambda: False)
    monkeypatch.setattr(bootstrap, "_open_audit_trail", lambda: None)
    monkeypatch.setattr(bootstrap, "_close_audit_trail", lambda: None)
    monkeypatch.setattr(
        otel, "shutdown_telemetry", lambda: otel.logger.info("Telemetry shut down")
    )
    monkeypatch.setattr(TenantAwareWorker, "is_horse", True, raising=False)

    _perform(_log_from_everywhere, job_id="j1", tenant="acme")

    written = lines()
    assert written[-1]["event"] == "Telemetry shut down"
    assert {_named(line) for line in written} == {
        ("acme", "j1", agent_job_run_id("j1"))
    }


def test_an_exported_library_line_names_the_job(lines) -> None:
    records: list[logging.LogRecord] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(to_otel_shape(record))

    keep = _Keep()
    logging.getLogger().addHandler(keep)
    _perform(lambda: logging.getLogger("lib").warning("x"), job_id="j1", tenant="acme")
    [record] = records
    assert _named(vars(record)) == ("acme", "j1", agent_job_run_id("j1"))


def test_a_nested_block_gives_the_outer_value_back(lines) -> None:
    with bind_context(request_id="outer"):
        with bind_context(request_id="inner"):
            pass
        get_logger("x").info("after")
    [line] = lines()
    assert line["request_id"] == "outer"
