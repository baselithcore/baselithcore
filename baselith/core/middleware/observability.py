"""
Observability Middleware.

Provides middleware for request ID tracking and logging context binding, and
joins the two correlation ids a deployment has — the ``X-Request-ID`` an
operator is handed in a bug report and the W3C trace id a tracing backend
indexes — so either one leads to the other:

* the request id is set as the ``baselith.request_id`` attribute of the
  server span, so a trace can be found from the id a caller quotes;
* the response carries a ``traceresponse`` header (W3C Trace Context Level 2:
  ``00-<trace-id>-<span-id>-<flags>``) whenever the request was traced, so a
  client — the console, an SDK, ``curl -i`` — can name the trace of the call
  it just made.
"""

import re
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from baselith.core.observability.logging import bind_context, current_trace_context
from baselith.core.observability.setup import request_id_ctx
from baselith.core.utils.logsafe import sanitize_log_value

# Accepted shape for a caller-supplied ``X-Request-ID``. Correlation ids in the
# wild are UUIDs, ULIDs, trace ids or short opaque tokens — a bounded ASCII
# token covers all of them. Anything else (CR/LF, whitespace, ``;``, non-ASCII,
# an 8 KiB blob) is replaced by a fresh UUID: the incoming value is echoed on
# the response, bound into every log line for the request and copied into the
# RFC 9457 ``request_id`` member, so an unvalidated header is a log-injection /
# header-injection primitive and an unbounded per-request allocation.
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")

#: Span attribute that carries the request id (read back by trace viewers).
REQUEST_ID_SPAN_ATTRIBUTE = "baselith.request_id"


def _tag_current_span(request_id: str) -> None:
    """Record the request id on the active server span, when one is recording."""
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        if span.is_recording():
            span.set_attribute(REQUEST_ID_SPAN_ATTRIBUTE, request_id)
    except Exception:  # silent-ok: tracing is optional; never fail the request
        return


def _traceresponse() -> bytes | None:
    """The ``traceresponse`` header value for the active span, or ``None``."""
    ctx = current_trace_context()
    if ctx is None:
        return None
    trace_id, span_id, sampled = ctx
    return f"00-{trace_id}-{span_id}-{'01' if sampled else '00'}".encode("ascii")


class RequestIdMiddleware:
    """Pure ASGI middleware that propagates ``X-Request-ID`` headers.

    An incoming id is honoured only when it matches ``_REQUEST_ID_RE``;
    otherwise (missing or unsafe) a UUID4 is generated. Either way the id is
    bound to ``request_id_ctx`` + the structlog context and echoed back.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = scope.get("headers") or []
        incoming_id = ""
        for name, value in headers:
            if name == b"x-request-id":
                incoming_id = value.decode("latin-1")
                break
        if _REQUEST_ID_RE.fullmatch(incoming_id):
            request_id = incoming_id
        else:
            request_id = str(uuid.uuid4())

        token = request_id_ctx.set(request_id)
        encoded_id = request_id.encode("latin-1")
        _tag_current_span(request_id)

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                response_headers = list(message.get("headers") or [])
                response_headers = [
                    (k, v)
                    for k, v in response_headers
                    if k not in (b"x-request-id", b"traceresponse")
                ]
                response_headers.append((b"x-request-id", encoded_id))
                traceresponse = _traceresponse()
                if traceresponse is not None:
                    response_headers.append((b"traceresponse", traceresponse))
                message["headers"] = response_headers
            await send(message)

        try:
            # The decoded path is caller-controlled and lands in every log
            # line of the request: single line, bounded.
            with bind_context(
                request_id=request_id,
                http_path=sanitize_log_value(scope.get("path", ""), max_length=256),
                http_method=scope.get("method", ""),
            ):
                await self.app(scope, receive, send_wrapper)
        finally:
            request_id_ctx.reset(token)
