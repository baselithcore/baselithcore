"""No credential of a URL reaches an exported span, whichever client sent it."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

pytest.importorskip("opentelemetry.instrumentation.httpx")

from opentelemetry.instrumentation import _semconv
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from baselith.core.observability import _span_urls, otel_instrumentation
from baselith.core.observability._span_errors import exportable_text
from baselith.core.observability.span_exporters import InMemoryExporter
from baselith.core.observability.tracing import Tracer
from baselith.core.observability.url_masking import mask_url

pytestmark = pytest.mark.unit

SECRETS = ("QUERYSECRET1", "CAPABILITYSECRET2", "USERSECRET3", "REDIRECTSECRET4")
PATH = "/api/s/CAPABILITYSECRET2/mcp?key=QUERYSECRET1&page=2"
#: Relative, with a comma: the instrumentation splits a header value on those.
LOCATION = "/cb/REDIRECTSECRET4/done?a=1,REDIRECTSECRET4&token=REDIRECTSECRET4"


class _Redirecting(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        first = self.path.startswith("/api/")
        self.send_response(302 if first else 200)
        if first:
            self.send_header("Location", LOCATION)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: Any) -> None:
        return


@pytest.fixture
def url() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Redirecting)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://bot:USERSECRET3@127.0.0.1:{server.server_port}{PATH}"
    server.shutdown()
    server.server_close()


@pytest.fixture(params=["", "http"], ids=["old-semconv", "new-semconv"])
def exporter(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[InMemorySpanExporter]:
    """The shipped httpx instrumentation, exporting to memory, headers captured."""
    stability = _semconv._OpenTelemetrySemanticConventionStability
    monkeypatch.setattr(stability, "_initialized", False)
    monkeypatch.setattr(stability, "_OTEL_SEMCONV_STABILITY_SIGNAL_MAPPING", {})
    monkeypatch.setenv("OTEL_SEMCONV_STABILITY_OPT_IN", request.param)
    prefix = "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT"
    monkeypatch.setenv(f"{prefix}_REQUEST", "referer")
    monkeypatch.setenv(f"{prefix}_RESPONSE", "location")

    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    instrumentor = HTTPXClientInstrumentor()
    installed = instrumentor.is_instrumented_by_opentelemetry
    if installed:
        instrumentor.uninstrument()
    shipped = otel_instrumentation._try_instrument

    def with_provider(*args: Any, **kwargs: Any) -> None:
        shipped(*args, tracer_provider=provider, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(otel_instrumentation, "_try_instrument", with_provider)
        otel_instrumentation.instrument_libraries(False, False, True)
    yield memory
    instrumentor.uninstrument()
    if installed:
        otel_instrumentation.instrument_libraries(False, False, True)


def _check(spans: Any, url: str) -> None:
    assert len(spans) == 2, "one span per hop"
    exported = "".join(span.to_json() for span in spans)
    assert [secret for secret in SECRETS if secret in exported] == []
    attribute = next(k for k in ("http.url", "url.full") if k in spans[0].attributes)
    assert spans[0].attributes[attribute] == mask_url(url), "the rule of the logs"
    assert "page=2" in spans[0].attributes[attribute]
    assert "http.response.header.location" in spans[0].attributes
    assert "http.request.header.referer" in spans[0].attributes


def test_a_sync_call_and_its_redirect(exporter: InMemorySpanExporter, url: str) -> None:
    with httpx.Client(follow_redirects=True) as client:
        assert client.get(url, headers={"Referer": url}).status_code == 200
    _check(exporter.get_finished_spans(), url)


async def test_an_async_call_and_its_redirect(
    exporter: InMemorySpanExporter, url: str
) -> None:
    async with httpx.AsyncClient(follow_redirects=True) as client:
        assert (await client.get(url, headers={"Referer": url})).status_code == 200
    _check(exporter.get_finished_spans(), url)


def test_a_url_that_cannot_be_masked_is_withheld_and_the_call_goes_on(
    exporter: InMemorySpanExporter, url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_: str) -> str:
        raise RuntimeError("bug")

    monkeypatch.setattr(_span_urls, "mask_url", broken)
    with httpx.Client() as client:
        assert client.get(url).status_code == 302
    (span,) = exporter.get_finished_spans()
    assert [secret for secret in SECRETS if secret in span.to_json()] == []


def _status_error() -> httpx.HTTPStatusError:
    request = httpx.Request("GET", f"https://api.example.com{PATH}")
    with pytest.raises(httpx.HTTPStatusError) as caught:
        httpx.Response(404, request=request).raise_for_status()
    return caught.value


def test_the_error_of_an_http_client_is_recorded_without_the_url() -> None:
    exporter = InMemoryExporter()
    tracer = Tracer("test-service", exporter=exporter)
    with pytest.raises(httpx.HTTPStatusError), tracer.start_span("tool.fetch"):
        raise _status_error()
    tracer.flush()
    (span,) = exporter.spans
    exported = repr(span.to_dict())
    assert [secret for secret in SECRETS if secret in exported] == []
    assert "404" in span.attributes["status.description"]


def test_an_error_raised_from_it_does_not_export_the_stack_that_quotes_it() -> None:
    wrapped = RuntimeError("the tool failed")
    wrapped.__cause__ = _status_error()
    # Not None: the tracer then records no stack trace.
    assert exportable_text(wrapped) == "the tool failed"
    assert exportable_text(RuntimeError("see https://example.com/docs")) is None
