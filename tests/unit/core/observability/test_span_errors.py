"""A span never carries what a database error quotes from the row."""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.observability._span_errors import database_error, exportable_text
from baselith.core.observability.span_exporters import InMemoryExporter
from baselith.core.observability.tracing import SpanStatus, Tracer
from baselith.core.services.llm.exceptions import LLMProviderError

pytestmark = [pytest.mark.unit]

ROW = "Key (email)=(ada@example.com) already exists."


class _UniqueViolation(Exception):
    """Shaped like a psycopg server error: a message and a SQLSTATE."""

    sqlstate = "23505"


class _ConnectionLost(Exception):
    """Shaped like a driver error with no SQLSTATE."""

    __module__ = "psycopg.errors"


def _raise_wrapped(*, hide: bool) -> None:
    try:
        raise _UniqueViolation(ROW)
    except _UniqueViolation as exc:
        if hide:
            raise RuntimeError("could not save the user") from None
        raise RuntimeError(f"could not save the user: {exc}") from exc


def _raise_while_handling() -> None:
    try:
        raise _UniqueViolation(ROW)
    except _UniqueViolation:
        raise LookupError("no fallback store")


def test_a_database_error_is_named_by_class_and_sqlstate() -> None:
    assert exportable_text(_UniqueViolation(ROW)) == "_UniqueViolation (SQLSTATE 23505)"
    assert exportable_text(_ConnectionLost("host db.internal")) == (
        "_ConnectionLost (database)"
    )
    assert exportable_text(ValueError("bad page size")) is None


def test_the_chain_a_traceback_prints_is_followed() -> None:
    with pytest.raises(RuntimeError) as wrapped:
        _raise_wrapped(hide=False)
    assert exportable_text(wrapped.value) == "RuntimeError (SQLSTATE 23505)"

    with pytest.raises(LookupError) as implicit:
        _raise_while_handling()
    assert isinstance(database_error(implicit.value), _UniqueViolation)

    # ``from None`` hides the database error from a traceback too: the outer
    # message is the author's own and may go.
    with pytest.raises(RuntimeError) as hidden:
        _raise_wrapped(hide=True)
    assert exportable_text(hidden.value) is None


def test_a_cycle_of_causes_ends() -> None:
    first, second = RuntimeError("a"), RuntimeError("b")
    first.__cause__, second.__cause__ = second, first
    assert database_error(first) is None


@pytest.mark.parametrize(
    "failing", [lambda: _raise_wrapped(hide=False), _raise_while_handling]
)
def test_the_span_around_a_failed_statement_exports_no_row(failing: Any) -> None:
    exporter = InMemoryExporter()
    tracer = Tracer("test-service", exporter=exporter)
    with pytest.raises((RuntimeError, LookupError)):
        with tracer.start_span("tool.save_user"):
            failing()
    tracer.flush()
    [span] = exporter.spans
    assert span.status == SpanStatus.ERROR
    exported = repr(span.to_dict())
    assert "ada@example.com" not in exported and "Key (email)" not in exported
    assert "SQLSTATE 23505" in span.attributes["status.description"]
    assert span.events[0]["attributes"]["message"].endswith("(SQLSTATE 23505)")


def test_any_other_error_keeps_its_message() -> None:
    exporter = InMemoryExporter()
    tracer = Tracer("test-service", exporter=exporter)
    with pytest.raises(ValueError):
        with tracer.start_span("failing"):
            raise ValueError("test error")
    tracer.flush()
    assert exporter.spans[0].attributes["status.description"] == "test error"


def test_the_bridged_span_gets_no_stack_trace_for_a_database_error() -> None:
    calls: list[tuple[str, Any]] = []

    class _OtelSpan:
        def record_exception(self, exc: BaseException) -> None:
            calls.append(("record_exception", exc))

        def set_attribute(self, key: str, value: Any) -> None:
            calls.append(("set_attribute", (key, value)))

        def set_status(self, status: Any) -> None:
            calls.append(("set_status", status.description))

    pytest.importorskip("opentelemetry.trace")
    Tracer._mark_otel_error(
        _OtelSpan(), _UniqueViolation(ROW), "_UniqueViolation (SQLSTATE 23505)"
    )
    assert calls == [
        ("set_attribute", ("error.type", "_UniqueViolation")),
        ("set_status", "_UniqueViolation (SQLSTATE 23505)"),
    ]
    calls.clear()
    Tracer._mark_otel_error(_OtelSpan(), ValueError("plain"))
    assert [name for name, _ in calls] == ["record_exception", "set_status"]


def test_a_providers_answer_is_in_neither_the_message_nor_the_stack() -> None:
    """The SDK's error quotes the body; the error raised over it does not."""

    class _SdkError(Exception):
        __module__ = "ollama._types"

    def _call(raised: type[Exception], message: str) -> Exception:
        try:
            raise _SdkError("bad key sk-live-9999 for prompt: my IBAN is DE89")
        except _SdkError as body:
            try:
                raise raised(message) from body
            except Exception as exc:
                return exc

    mapped = _call(LLMProviderError, "Ollama error: ResponseError (HTTP 400)")
    assert exportable_text(mapped) == "Ollama error: ResponseError (HTTP 400)"
    # One that is not worded by the framework may repeat the body.
    assert exportable_text(_call(RuntimeError, "my IBAN is DE89")) == "RuntimeError"
    assert exportable_text(_SdkError("my IBAN is DE89")) == "_SdkError"
    # No provider behind it: as any other exception.
    assert exportable_text(LLMProviderError("no model configured")) is None
