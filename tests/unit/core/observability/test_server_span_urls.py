"""The URL of an inbound request is masked on the server span, like in the logs."""

from __future__ import annotations

import functools
from typing import Any

import pytest

pytest.importorskip("opentelemetry.instrumentation.fastapi")

from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.instrumentation import _semconv
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from baselith.core.observability import otel_instrumentation

SECRETS = ("CAPABILITY42x", "QUERYSECRET7", "OAUTHCODE9")
URL = "/api/s/CAPABILITY42x/mcp?token=QUERYSECRET7&code=OAUTHCODE9&page=2"


def _speak(monkeypatch: pytest.MonkeyPatch, semconv: str) -> None:
    """Pick the attribute names: the old convention, or the current one."""
    stability = _semconv._OpenTelemetrySemanticConventionStability
    monkeypatch.setattr(stability, "_initialized", False)
    monkeypatch.setattr(stability, "_OTEL_SEMCONV_STABILITY_SIGNAL_MAPPING", {})
    monkeypatch.setenv("OTEL_SEMCONV_STABILITY_OPT_IN", semconv)


def _spans(monkeypatch: pytest.MonkeyPatch, url: str) -> list[ReadableSpan]:
    """The spans of one request to an app instrumented the way ours is."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    app = FastAPI()

    @app.get("/api/s/{capability}/mcp")
    def served(capability: str) -> dict[str, Any]:
        return {"seen": capability}

    from opentelemetry.instrumentation import fastapi as instrumentation

    real = instrumentation.FastAPIInstrumentor.instrument_app
    monkeypatch.setattr(
        instrumentation.FastAPIInstrumentor,
        "instrument_app",
        # Wrapped: ours reads the signature to learn what this version accepts.
        staticmethod(
            functools.wraps(real)(
                lambda a, **kw: real(a, tracer_provider=provider, **kw)
            )
        ),
    )
    otel_instrumentation._instrument_app(app)
    with TestClient(app) as client:
        client.get(url)
    return list(exporter.get_finished_spans())


@pytest.mark.parametrize("semconv", ["", "http"], ids=["old-semconv", "new-semconv"])
@pytest.mark.parametrize("url", [URL, URL.replace("/mcp", "/unknown")])
def test_no_secret_of_the_url_reaches_the_server_span(
    monkeypatch: pytest.MonkeyPatch, url: str, semconv: str
) -> None:
    _speak(monkeypatch, semconv)
    spans = _spans(monkeypatch, url)

    assert spans
    for span in spans:
        told = f"{span.name} {dict(span.attributes or {})}"
        assert [secret for secret in SECRETS if secret in told] == []


def test_the_route_and_what_is_plain_stay_readable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _speak(monkeypatch, "")
    (span,) = _spans(monkeypatch, URL)
    attributes = dict(span.attributes or {})

    assert span.name == "GET /api/s/{capability}/mcp"
    assert attributes["http.route"] == "/api/s/{capability}/mcp"
    assert "page=2" in str(attributes["http.url"])
    assert str(attributes["http.target"]).startswith("/api/s/<h:")
