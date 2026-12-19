"""A structlog record reaches the collector in the OTel log data model's shape.

Before, the OTLP body was the whole event dict (``event``, ``level``,
``timestamp`` and the trace ids the record already carries natively) and
structlog's ``_logger`` object was offered as an attribute.
"""

from __future__ import annotations

import logging

import pytest

from baselith.core.observability.otel_log_records import (
    MAX_ATTRIBUTE_CHARS,
    structured_handler_class,
    to_otel_shape,
)

pytestmark = [pytest.mark.unit]


def _structlog_record(event: dict) -> logging.LogRecord:
    record = logging.LogRecord(
        "baselith.core.x", logging.ERROR, __file__, 7, "", None, None
    )
    record.msg = event
    record._logger = object()  # structlog's wrap_for_formatter extras
    record._name = "error"
    record.otelTraceID = "a" * 32
    record._baselith_log_context = {"request_id": "rid"}
    return record


def test_body_is_the_event_and_fields_become_attributes():
    record = _structlog_record(
        {
            "event": "payment failed",
            "level": "error",
            "logger": "baselith.core.x",
            "timestamp": "2026-12-11T00:00:00Z",
            "trace_id": "a" * 32,
            "span_id": "b" * 16,
            "trace_flags": "01",
            "order_id": 42,
            "tags": ["a", "b"],
            "payload": {"nested": True},
            "name": "collides with LogRecord.name",
            "exception": "Traceback (most recent call last):\n  ...\nValueError: bad amount",
        }
    )
    shaped = to_otel_shape(record)
    attrs = vars(shaped)

    assert shaped.getMessage() == "payment failed"
    assert shaped.name == "baselith.core.x"  # never overwritten by a bound field
    assert attrs["baselith.name"] == "collides with LogRecord.name"
    assert attrs["order_id"] == 42
    assert attrs["tags"] == ["a", "b"]
    assert attrs["payload"] == "{'nested': True}"
    assert attrs["exception.type"] == "ValueError"
    assert attrs["exception.message"] == "bad amount"
    for gone in (
        "_logger",
        "_name",
        "otelTraceID",
        "_baselith_log_context",
        "trace_id",
        "span_id",
        "level",
        "timestamp",
        "event",
    ):
        assert gone not in attrs
    assert isinstance(record.msg, dict)  # the original record is untouched


def test_long_values_are_cut():
    shaped = to_otel_shape(_structlog_record({"event": "e", "sql": "x" * 10_000}))
    assert len(vars(shaped)["sql"]) == MAX_ATTRIBUTE_CHARS + 1


def test_foreign_record_keeps_its_message_and_loses_plumbing():
    record = logging.LogRecord(
        "httpx", logging.INFO, __file__, 1, "GET %s", ("u",), None
    )
    record.otelTraceID = "a" * 32
    record.request_id = "-"
    shaped = to_otel_shape(record)
    assert shaped.getMessage() == "GET u"
    assert "otelTraceID" not in vars(shaped)
    assert "request_id" not in vars(shaped)


def test_handler_class_shapes_before_emitting():
    seen: list[logging.LogRecord] = []

    class Base(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record)

    cls = structured_handler_class(Base)
    assert structured_handler_class(Base) is cls  # cached
    cls().emit(_structlog_record({"event": "hello", "k": "v"}))
    assert seen[0].getMessage() == "hello"
    assert vars(seen[0])["k"] == "v"
