"""The request id and the trace id lead to each other.

An operator is handed an ``X-Request-ID`` (a bug report, a problem document);
a tracing backend indexes trace ids. ``RequestIdMiddleware`` writes the first
onto the server span and returns the second as ``traceresponse``; an RFC 9457
problem document carries both.
"""

from __future__ import annotations

import json

import pytest

from baselith.core.api.errors import problem_response
from baselith.core.middleware.observability import (
    REQUEST_ID_SPAN_ATTRIBUTE,
    RequestIdMiddleware,
)

pytestmark = [pytest.mark.unit]

sdk_trace = pytest.importorskip("opentelemetry.sdk.trace")
otel_trace = pytest.importorskip("opentelemetry.trace")
in_memory = pytest.importorskip(
    "opentelemetry.sdk.trace.export.in_memory_span_exporter"
)
span_export = pytest.importorskip("opentelemetry.sdk.trace.export")


@pytest.fixture
def traced():
    exporter = in_memory.InMemorySpanExporter()
    provider = sdk_trace.TracerProvider()
    provider.add_span_processor(span_export.SimpleSpanProcessor(exporter))
    return provider.get_tracer("test"), exporter


async def _call(middleware: RequestIdMiddleware, headers: list) -> dict[bytes, bytes]:
    sent: list = []

    async def receive():
        return {"type": "http.request"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/x", "headers": headers}
    await middleware(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    return dict(start["headers"])


def _app():
    async def downstream(scope, receive, send):
        # A stale value set downstream is replaced, never duplicated.
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"traceresponse", b"stale")],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    return RequestIdMiddleware(downstream)


async def test_traced_request_tags_span_and_returns_traceresponse(traced):
    tracer, exporter = traced
    with tracer.start_as_current_span("GET /x") as span:
        headers = await _call(_app(), [(b"x-request-id", b"rid-42")])
    ctx = span.get_span_context()

    assert headers[b"traceresponse"] == (
        f"00-{ctx.trace_id:032x}-{ctx.span_id:016x}-01".encode()
    )
    (finished,) = exporter.get_finished_spans()
    assert finished.attributes[REQUEST_ID_SPAN_ATTRIBUTE] == "rid-42"


async def test_untraced_request_has_no_traceresponse():
    headers = await _call(_app(), [])
    assert b"traceresponse" not in headers
    assert b"x-request-id" in headers


async def test_problem_document_carries_the_trace_id(traced):
    tracer, _ = traced
    with tracer.start_as_current_span("GET /x") as span:
        response = problem_response(status_code=500, code="internal", detail="boom")
    body = json.loads(response.body)
    assert body["trace_id"] == f"{span.get_span_context().trace_id:032x}"

    outside = json.loads(
        problem_response(status_code=500, code="internal", detail="boom").body
    )
    assert "trace_id" not in outside
