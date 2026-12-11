"""Every log line can be joined to the request and the trace that made it.

The console pipeline formats on a ``QueueListener`` thread. structlog events
were stamped on the caller, but *foreign* records (uvicorn's access line,
``httpx``, any library) went through the pre-chain on the listener thread,
where there is no request context and no current span — so exactly the lines
an operator follows from a slow request carried no ``trace_id``, ``span_id``
or ``request_id``. These tests pin that both kinds of record carry all of it,
and that the extra sinks (file, OTLP) keep it.
"""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator

import pytest
import structlog

from baselith.core.observability import logging as log_mod
from baselith.core.observability.logging import (
    add_log_sink,
    bind_context,
    configure_logging,
    get_logger,
    install_correlation_record_factory,
    log_sinks,
    record_correlation,
)

pytestmark = [pytest.mark.unit]

otel_trace = pytest.importorskip("opentelemetry.trace")
sdk_trace = pytest.importorskip("opentelemetry.sdk.trace")


@pytest.fixture
def tracer() -> object:
    """A real SDK tracer, not installed globally (spans are still current)."""
    return sdk_trace.TracerProvider().get_tracer("test")


@pytest.fixture
def pipeline() -> Iterator[io.StringIO]:
    """Configure the real JSON pipeline into a buffer, then restore everything."""
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    saved_factory = logging.getLogRecordFactory()
    saved_structlog = structlog.get_config()
    buf = io.StringIO()
    configure_logging(level="DEBUG", json_output=True, stream=buf)
    try:
        yield buf
    finally:
        log_mod._stop_log_listener()
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)
        logging.setLogRecordFactory(saved_factory)
        structlog.configure(**saved_structlog)
        log_mod._foreign_pre_chain = None


def _lines(buf: io.StringIO) -> list[dict[str, object]]:
    log_mod._stop_log_listener()  # drains the queue
    return [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]


def _ids(span: object) -> tuple[str, str]:
    ctx = span.get_span_context()  # type: ignore[attr-defined]
    return f"{ctx.trace_id:032x}", f"{ctx.span_id:016x}"


def test_foreign_and_structlog_records_carry_trace_and_request(pipeline, tracer):
    with tracer.start_as_current_span("request") as span:  # type: ignore[attr-defined]
        with bind_context(request_id="rid-1"):
            get_logger("baselith.core.example").info("native line")
            logging.getLogger("httpx").info("HTTP Request: GET %s", "https://x")
    trace_id, span_id = _ids(span)

    native, foreign = _lines(pipeline)
    for line in (native, foreign):
        assert line["trace_id"] == trace_id
        assert line["span_id"] == span_id
        assert line["trace_flags"] == "01"
        assert line["request_id"] == "rid-1"
    assert foreign["event"] == "HTTP Request: GET https://x"


def test_unsampled_span_is_flagged_00(pipeline):
    from opentelemetry.sdk.trace.sampling import ALWAYS_OFF

    tracer = sdk_trace.TracerProvider(sampler=ALWAYS_OFF).get_tracer("test")
    # A non-recording span still has a valid context: the line is groupable
    # by trace id, but a reader must know there is no waterfall to open.
    with tracer.start_as_current_span("dropped"):
        logging.getLogger("uvicorn.access").info("GET / 200")

    (line,) = _lines(pipeline)
    assert line["trace_flags"] == "00"
    assert len(str(line["trace_id"])) == 32


def test_no_span_no_correlation_fields(pipeline):
    logging.getLogger("httpx").info("outside any request")
    (line,) = _lines(pipeline)
    assert "trace_id" not in line
    assert "request_id" not in line


def test_record_factory_is_installed_once():
    saved = logging.getLogRecordFactory()
    try:
        install_correlation_record_factory()
        first = logging.getLogRecordFactory()
        install_correlation_record_factory()
        assert logging.getLogRecordFactory() is first
    finally:
        logging.setLogRecordFactory(saved)


def test_record_correlation_reads_both_record_kinds(tracer):
    saved = logging.getLogRecordFactory()
    try:
        install_correlation_record_factory()
        with tracer.start_as_current_span("s") as span:  # type: ignore[attr-defined]
            with bind_context(request_id="rid-2"):
                foreign = logging.getLogger("x").makeRecord(
                    "x", logging.INFO, __file__, 1, "m", (), None
                )
    finally:
        logging.setLogRecordFactory(saved)
    trace_id, span_id = _ids(span)
    assert record_correlation(foreign) == {
        "trace_id": trace_id,
        "span_id": span_id,
        "trace_flags": "01",
        "request_id": "rid-2",
    }
    native = logging.LogRecord(
        "x", logging.INFO, __file__, 1, {"event": "e"}, None, None
    )
    native.msg = {"event": "e", "trace_id": "a" * 32, "span_id": "b" * 16}
    assert record_correlation(native) == {"trace_id": "a" * 32, "span_id": "b" * 16}


def test_file_sink_writes_json_behind_the_listener(pipeline, tmp_path, tracer):
    target = tmp_path / "app.log"
    handler = logging.FileHandler(target)
    assert add_log_sink(handler) is True
    assert handler in log_sinks()
    assert handler not in logging.getLogger().handlers  # never on the caller

    with tracer.start_as_current_span("s"):  # type: ignore[attr-defined]
        get_logger("baselith.core.example").info("to file", user="u1")
        logging.getLogger("httpx").info("foreign to file")
    _lines(pipeline)
    handler.close()

    native, foreign = (json.loads(line) for line in target.read_text().splitlines())
    assert native["event"] == "to file" and native["user"] == "u1"
    assert foreign["event"] == "foreign to file"
    assert native["trace_id"] == foreign["trace_id"]


def test_add_log_sink_without_a_pipeline_falls_back_to_root(monkeypatch):
    monkeypatch.setattr(log_mod, "_log_listener", None)
    handler = logging.NullHandler()
    root = logging.getLogger()
    try:
        assert add_log_sink(handler) is False
        assert handler in root.handlers
    finally:
        root.removeHandler(handler)


def test_masking_filter_leaves_structlog_event_dicts_alone():
    """Stringifying the event dict made the formatter drop every line."""
    from baselith.core.observability.setup import SensitiveDataFilter

    record = logging.LogRecord("x", logging.INFO, __file__, 1, "m", None, None)
    record.msg = {"event": "already redacted"}
    assert SensitiveDataFilter().filter(record) is True
    assert record.msg == {"event": "already redacted"}

    foreign = logging.LogRecord(
        "x",
        logging.INFO,
        __file__,
        1,
        "token=%s",
        ("sk-abcdefghijklmnopqrstuvwx",),
        None,
    )
    SensitiveDataFilter().filter(foreign)
    assert "sk-abcdefghijklmnopqrstuvwx" not in str(foreign.msg)
