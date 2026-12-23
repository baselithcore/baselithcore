"""SQL spans: when they are opened, and that they never carry data."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from baselith.core.config.observability import ObservabilityConfig
from baselith.core.config.overrides import override_config
from baselith.core.db._spans import summarise
from baselith.core.db._tracking import (
    TrackingAsyncCursor,
    TrackingCursor,
    _statement_span,
)

SECRET = "row-value-that-must-not-leave"


@pytest.fixture
def exported(monkeypatch: pytest.MonkeyPatch) -> InMemorySpanExporter:
    """A private provider, so the process-global one is never replaced."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)
    return exporter


@pytest.fixture
def spans_on() -> Any:
    with override_config(ObservabilityConfig(db_spans_enabled=True)):
        yield


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("SELECT * FROM documents WHERE id = %s", ("SELECT", "documents")),
        ("  select 1", ("SELECT", None)),
        ('SELECT a FROM ONLY "Order Lines" l', ("SELECT", "Order Lines")),
        ("SELECT a FROM app.runs r JOIN x ON true", ("SELECT", "app.runs")),
        ("SELECT EXTRACT(EPOCH FROM created_at) FROM jobs", ("SELECT", "jobs")),
        ("SELECT (SELECT max(v) FROM inner_t) FROM outer_t", ("SELECT", "outer_t")),
        ("SELECT a IS DISTINCT FROM b FROM t", ("SELECT", "t")),
        ("INSERT INTO feedback (a) VALUES (%s)", ("INSERT", "feedback")),
        ("UPDATE runs SET a = 1", ("UPDATE", "runs")),
        ("DELETE FROM outbox WHERE id = %s", ("DELETE", "outbox")),
        ("-- note\nDELETE FROM outbox", ("DELETE", "outbox")),
        ("/* a */ SELECT 1 FROM t", ("SELECT", "t")),
        ("WITH due AS (SELECT 1) UPDATE t SET a = 1", ("WITH", None)),
        ("CREATE TABLE t (a int)", ("CREATE", None)),
        ("", ("UNKNOWN", None)),
    ],
)
def test_the_operation_and_the_table_are_named(statement, expected) -> None:
    assert summarise(statement) == expected


@pytest.mark.parametrize(
    "statement",
    [
        f"SELECT ' FROM {SECRET}'",
        f"SELECT 'it''s FROM {SECRET}'",
        f"SELECT ' FROM {SECRET}",  # cut inside the literal
        f"SELECT E'a\\' FROM {SECRET} \\'b'",
        f"SELECT $$ FROM {SECRET} $$",
        f"SELECT 1 -- FROM {SECRET}",
    ],
)
def test_an_inlined_value_is_never_taken_for_a_table(statement) -> None:
    assert summarise(statement) == ("SELECT", None)


def test_a_span_names_the_statement_without_its_text(exported, spans_on) -> None:
    tracer = trace.get_tracer("test")
    with (
        tracer.start_as_current_span("request") as parent,
        _statement_span(f"SELECT a FROM documents WHERE owner = '{SECRET}'"),
    ):
        pass

    span = next(s for s in exported.get_finished_spans() if s.name != "request")
    assert span.name == "SELECT documents"
    assert span.kind is trace.SpanKind.CLIENT
    assert span.parent.span_id == parent.get_span_context().span_id
    assert dict(span.attributes) == {
        "db.system.name": "postgresql",
        "db.operation.name": "SELECT",
        "db.query.summary": "SELECT documents",
        "db.collection.name": "documents",
    }
    assert SECRET not in span.to_json()


def test_a_failure_exports_its_class_and_sqlstate_not_its_message(
    exported, spans_on
) -> None:
    class UniqueViolation(Exception):
        sqlstate = "23505"

    tracer = trace.get_tracer("test")
    with tracer.start_as_current_span("request"), pytest.raises(UniqueViolation):
        with _statement_span("INSERT INTO users (email) VALUES (%s)"):
            raise UniqueViolation(f"Key (email)=({SECRET}) already exists")

    span = next(s for s in exported.get_finished_spans() if s.name != "request")
    assert span.status.status_code is trace.StatusCode.ERROR
    assert span.attributes["error.type"].endswith("UniqueViolation")
    assert span.attributes["db.response.status_code"] == "23505"
    assert SECRET not in span.to_json()


@pytest.mark.parametrize("method", ["execute", "executemany"])
async def test_both_cursors_run_their_statement_inside_the_span(
    method, exported, spans_on, monkeypatch
) -> None:
    recording: list[bool] = []

    def run(*_: Any, **__: Any) -> None:
        recording.append(exported.get_finished_spans() == ())

    async def arun(*_: Any, **__: Any) -> None:
        run()

    monkeypatch.setattr(psycopg.Cursor, method, run)
    monkeypatch.setattr(psycopg.AsyncCursor, method, arun)
    with trace.get_tracer("test").start_as_current_span("request"):
        getattr(TrackingCursor.__new__(TrackingCursor), method)("SELECT 1", [])
        exported.clear()
        cursor = TrackingAsyncCursor.__new__(TrackingAsyncCursor)
        await getattr(cursor, method)("SELECT 1", [])
        assert [s.name for s in exported.get_finished_spans()] == ["SELECT"]

    assert recording == [True, True]


def test_off_by_default(exported) -> None:
    with (
        trace.get_tracer("test").start_as_current_span("request"),
        _statement_span("SELECT 1"),
    ):
        pass

    assert [s.name for s in exported.get_finished_spans()] == ["request"]


def test_no_span_outside_a_recorded_request(exported, spans_on) -> None:
    with _statement_span("SELECT 1"):
        pass

    assert exported.get_finished_spans() == ()


def test_a_query_that_cannot_be_rendered_still_runs(exported, spans_on) -> None:
    ran = False
    with trace.get_tracer("test").start_as_current_span("request"):
        with _statement_span(SimpleNamespace()):
            ran = True

    assert ran
    assert exported.get_finished_spans()[0].name == "UNKNOWN"


def test_the_contributed_instrumentor_steps_aside(monkeypatch, spans_on) -> None:
    from baselith.core.observability import otel_instrumentation as wiring

    asked: list[str] = []
    monkeypatch.setattr(
        wiring, "_try_instrument", lambda module, *a, **k: asked.append(module)
    )
    wiring.instrument_libraries(False, False, False)
    assert asked == []

    with override_config(ObservabilityConfig(db_spans_enabled=False)):
        wiring.instrument_libraries(False, False, False)
    assert asked == ["opentelemetry.instrumentation.psycopg"]


@pytest.mark.parametrize(
    "statement",
    [
        'SELECT 1 FROM "ada@example.com is a customer"',
        f"INSERT INTO {'t' * 64} (a) VALUES (1)",
        'UPDATE "we; drop" SET a = 1',
    ],
)
def test_a_name_that_is_not_a_plain_identifier_is_not_exported(statement) -> None:
    """A quoted name can hold any text, a caller's included; a span names only
    ``schema.table`` of words and spaces at Postgres's own length."""
    from baselith.core.db._spans import summarise

    verb, table = summarise(statement)
    assert verb in {"SELECT", "INSERT", "UPDATE"} and table is None
    assert summarise('SELECT 1 FROM public."Documents"') == (
        "SELECT",
        "public.Documents",
    )
