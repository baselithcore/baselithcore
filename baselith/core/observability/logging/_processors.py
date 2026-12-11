"""structlog processors split out of :mod:`baselith.core.observability.logging`.

Both are pure event-dict transforms with no dependency on the rest of the
pipeline's module state, so they live here to keep that module under the
file-size cap.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any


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
    from ._correlation import current_trace_context

    ctx = current_trace_context()
    if ctx is not None:
        event_dict["trace_id"], event_dict["span_id"], sampled = ctx
        event_dict["trace_flags"] = "01" if sampled else "00"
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


__all__ = ["add_otel_context", "_count_log_record"]
