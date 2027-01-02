"""structlog processors and log-record correlation of the logging pipeline.

Split out of :mod:`baselith.core.observability.logging` to keep that module
under the file-size cap, and kept in ONE module on purpose: everything here
runs on the first log line of every process (the record factory is installed
when logging is configured, :func:`add_otel_context` sits in every chain), so a
module of its own would be imported by every start-up and the import-cost
budget (``benchmarks/baseline.json``) counts modules, not lines.

Trace and request correlation for every log record, structlog or foreign.

A log line is only useful in an incident if it can be joined to the request
that produced it. structlog's own processors (``merge_contextvars``,
:func:`~._processors.add_otel_context`) do that for structlog events because
they run on the caller, inside the request's context. A *foreign* record —
uvicorn's access line, an ``httpx`` request, any third-party library — reaches
structlog only in ``ProcessorFormatter``'s pre-chain, which the
non-blocking pipeline runs on the ``QueueListener`` thread. That thread has no
request context and no current span, so those lines were written with no
``trace_id``, no ``span_id`` and no ``request_id``: exactly the lines an
operator follows from a slow request were the ones that could not be followed.

The fix is to capture the context where it exists, when the record is made:

* :func:`install_correlation_record_factory` wraps the stdlib ``LogRecord``
  factory so every record carries the active trace context under the
  attribute names the OpenTelemetry logging instrumentation uses
  (``otelTraceID``, ``otelSpanID``, ``otelTraceSampled``), plus a snapshot of
  the structlog context variables (``request_id`` and friends). Any handler —
  the console listener, a file sink, a plugin's ring buffer — can read them
  whatever thread it runs on.
* :func:`add_record_correlation` is the pre-chain processor that copies them
  into a foreign record's event dict, using the field names of the
  OpenTelemetry "trace context in non-OTLP log formats" convention
  (``trace_id``, ``span_id``, ``trace_flags``).
"""

from __future__ import annotations

import logging
import sys
from collections.abc import MutableMapping
from typing import Any, Final

#: Record attribute holding the structlog context captured at creation.
LOG_CONTEXT_ATTR: Final = "_baselith_log_context"
#: Record attributes holding the trace context (OTel logging-instrumentation names).
TRACE_ID_ATTR: Final = "otelTraceID"
SPAN_ID_ATTR: Final = "otelSpanID"
TRACE_SAMPLED_ATTR: Final = "otelTraceSampled"

#: Every attribute this module stamps; a sink that maps record attributes to
#: its own fields (OTLP) drops these, the trace context travels natively there.
CORRELATION_ATTRS: Final = frozenset(
    {LOG_CONTEXT_ATTR, TRACE_ID_ATTR, SPAN_ID_ATTR, TRACE_SAMPLED_ATTR}
)

_MARKER: Final = "_baselith_correlation_factory"


def current_trace_context() -> tuple[str, str, bool] | None:
    """``(trace_id, span_id, sampled)`` of the active span, or ``None``.

    Ids are lowercase zero-padded hex, as on the W3C ``traceparent`` wire.
    ``None`` when OpenTelemetry is absent or no valid span is current.
    """
    try:
        from opentelemetry import trace

        ctx = trace.get_current_span().get_span_context()
        if not ctx.is_valid:
            return None
        return (
            f"{ctx.trace_id:032x}",
            f"{ctx.span_id:016x}",
            bool(ctx.trace_flags & 0x01),
        )
    except Exception:  # silent-ok: runs inside logging; logging here recurses
        return None


def bound_run_id() -> str | None:
    """The run being executed, if there is one.

    Read only from a module already loaded: no run is bound before it is, and
    importing it here would load the configuration from inside a log call.
    """
    context = sys.modules.get("baselith.core.context")
    read = getattr(context, "get_current_run_id", None)
    return read() if read is not None else None


def _structlog_context() -> dict[str, Any] | None:
    run_id = bound_run_id()
    own = {"run_id": run_id} if run_id else {}
    try:
        from structlog.contextvars import get_contextvars

        ctx = {**own, **get_contextvars()}
    except Exception:  # silent-ok: structlog is optional; logging here recurses
        return own or None
    return ctx or None


def install_correlation_record_factory() -> None:
    """Stamp trace context and structlog context on every new ``LogRecord``.

    Idempotent: a second call (re-configuration) does not wrap twice. Chains
    whatever factory is installed, so another wrapper (the ``request_id``
    stamp in :mod:`baselith.core.observability.setup`) keeps working.
    """
    previous = logging.getLogRecordFactory()
    if getattr(previous, _MARKER, False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        trace_ctx = current_trace_context()
        if trace_ctx is not None:
            trace_id, span_id, sampled = trace_ctx
            setattr(record, TRACE_ID_ATTR, trace_id)
            setattr(record, SPAN_ID_ATTR, span_id)
            setattr(record, TRACE_SAMPLED_ATTR, sampled)
        context = _structlog_context()
        if context is not None:
            setattr(record, LOG_CONTEXT_ATTR, context)
        return record

    setattr(factory, _MARKER, True)
    logging.setLogRecordFactory(factory)


def record_correlation(record: logging.LogRecord) -> dict[str, Any]:
    """The correlation fields a record carries, in log-field form.

    Returns ``trace_id``/``span_id``/``trace_flags`` when the record was made
    inside a span, plus ``request_id`` when the request context was bound —
    whichever exist, nothing else. For a structlog record the event dict is
    the authority (its processors ran on the caller); for a foreign record the
    attributes stamped by :func:`install_correlation_record_factory` are.
    """
    out: dict[str, Any] = {}
    if isinstance(record.msg, dict):
        for key in ("trace_id", "span_id", "trace_flags", "request_id"):
            value = record.msg.get(key)
            if value:
                out[key] = value
        if out:
            return out
    trace_id = getattr(record, TRACE_ID_ATTR, "")
    if trace_id:
        out["trace_id"] = trace_id
        out["span_id"] = getattr(record, SPAN_ID_ATTR, "")
        out["trace_flags"] = (
            "01" if getattr(record, TRACE_SAMPLED_ATTR, False) else "00"
        )
    request_id = (getattr(record, LOG_CONTEXT_ATTR, None) or {}).get("request_id")
    if request_id:
        out["request_id"] = request_id
    return out


def add_record_correlation(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Pre-chain processor: give a foreign record the context it was made in.

    Reads the attributes stamped at creation from ``event_dict["_record"]``
    (set by ``ProcessorFormatter``), so it is correct on whatever thread the
    formatter runs. Values already present in the event dict win.
    """
    record = event_dict.get("_record")
    if not isinstance(record, logging.LogRecord):
        return event_dict
    try:
        for key, value in (getattr(record, LOG_CONTEXT_ATTR, None) or {}).items():
            event_dict.setdefault(key, value)
        trace_id = getattr(record, TRACE_ID_ATTR, "")
        if trace_id:
            event_dict.setdefault("trace_id", trace_id)
            event_dict.setdefault("span_id", getattr(record, SPAN_ID_ATTR, ""))
            sampled = getattr(record, TRACE_SAMPLED_ATTR, False)
            event_dict.setdefault("trace_flags", "01" if sampled else "00")
    except Exception:  # silent-ok: structlog processor; logging here recurses
        pass
    return event_dict


def add_otel_context(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """
    structlog processor that injects the active OpenTelemetry trace context.

    Adds ``trace_id``/``span_id`` (zero-padded hex, W3C format) and
    ``trace_flags`` (``01`` sampled, ``00`` not) to every log entry made inside
    a span — the field names of the OpenTelemetry convention for trace context
    in non-OTLP log formats — enabling trace↔log correlation in backends like
    Grafana/Tempo/Loki. ``trace_flags`` tells a reader whether the trace was
    kept: a line from an unsampled request can still be grouped by its
    ``trace_id``, but there is no waterfall to open. No-op when the OTel SDK is
    absent or no span is active, so it is always safe to keep in the chain.
    """
    ctx = current_trace_context()
    if ctx is not None:
        event_dict["trace_id"], event_dict["span_id"], sampled = ctx
        event_dict["trace_flags"] = "01" if sampled else "00"
    return event_dict


def add_run_id(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """structlog processor: name the run a line was written in, if there is one."""
    run_id = bound_run_id()
    if run_id:
        event_dict.setdefault("run_id", run_id)
    return event_dict


def _count_log_record(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """structlog processor: tally emitted records by level, for alerting.

    The log viewers in this codebase (baselithcontrol's ring/Redis tail) cap
    retention, so an error spike that scrolls past the window leaves no
    trace there. A Prometheus counter is cheap, unbounded in time, and is
    what an alerting rule can actually fire on. Imported lazily (like
    :func:`add_otel_context` imports OTel) so a module that only needs
    logging never pays for the metrics stack, and a failure here can never
    break the pipeline it instruments.
    """
    try:
        from baselith.core.observability.metrics import LOG_RECORDS_TOTAL

        LOG_RECORDS_TOTAL.labels(
            level=str(event_dict.get("level", "info")).upper()
        ).inc()
    except Exception:  # silent-ok: a metrics failure must never break logging
        pass
    return event_dict


__all__ = [
    "CORRELATION_ATTRS",
    "LOG_CONTEXT_ATTR",
    "SPAN_ID_ATTR",
    "TRACE_ID_ATTR",
    "TRACE_SAMPLED_ATTR",
    "_count_log_record",
    "add_otel_context",
    "add_record_correlation",
    "current_trace_context",
    "install_correlation_record_factory",
    "record_correlation",
]
