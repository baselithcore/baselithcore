"""Shape a structlog record for the OpenTelemetry log data model.

The SDK's ``LoggingHandler`` maps a stdlib record to an OTel ``LogRecord``:
the body is the message, every non-standard record attribute becomes an
attribute, and the trace context comes from the active span. A structlog
record does not fit that mapping as it stands. Its message *is* the event dict,
so the body became the whole dict — ``event``, ``level``, ``timestamp`` and
the ``trace_id`` the record already carries natively — and structlog's own
plumbing (``_logger``, a ``BoundLogger`` object; ``_name``) was offered as
attributes the exporter then had to drop with a warning.

:func:`to_otel_shape` returns a copy in the shape the data model expects:
body = the event text, one attribute per bound field (``user_id``,
``plugin``, ``request_id`` …), the traceback as the semantic-convention
``exception.type``/``exception.message``/``exception.stacktrace``, and
none of the correlation stamps (they travel in the record's trace context).
The original record is untouched — the console and file sinks still render it.
"""

from __future__ import annotations

import copy
import logging
from typing import Any, Final

from baselith.core.observability.logging._processors import (
    CORRELATION_ATTRS,
    LOG_CONTEXT_ATTR,
)

#: Event-dict keys that the data model carries elsewhere (body, severity,
#: timestamp, scope name, trace context), so they are not attributes.
_EVENT_KEYS_NOT_ATTRIBUTES: Final = frozenset(
    {
        "event",
        "level",
        "logger",
        "logger_name",
        "timestamp",
        "trace_id",
        "span_id",
        "trace_flags",
        "exception",
        "exc_info",
        "stack_info",
        "_record",
        "_from_structlog",
    }
)
#: Record attributes that are pipeline plumbing, never telemetry.
_PLUMBING_ATTRS: Final = CORRELATION_ATTRS | {"_logger", "_name"}

#: An attribute value longer than this is cut: a bound prompt or SQL text can
#: otherwise turn one log line into a megabyte of export.
MAX_ATTRIBUTE_CHARS: Final = 4096

_STANDARD_RECORD_ATTRS: Final = frozenset(
    vars(logging.LogRecord("", 0, "", 0, "", None, None))
) | {"message", "asctime", "taskName"}


def _coerce(value: Any) -> Any:
    """An OTLP-exportable attribute value (scalar or homogeneous scalar list)."""
    if isinstance(value, bool | int | float):
        return value
    if isinstance(value, list | tuple) and all(
        isinstance(item, str | bool | int | float) for item in value
    ):
        return [_coerce(item) for item in value]
    text = value if isinstance(value, str) else str(value)
    if len(text) > MAX_ATTRIBUTE_CHARS:
        return text[:MAX_ATTRIBUTE_CHARS] + "…"
    return text


def _exception_attributes(stacktrace: str) -> dict[str, str]:
    """``exception.*`` semantic-convention attributes from a rendered traceback."""
    attrs = {"exception.stacktrace": _coerce(stacktrace)}
    last = stacktrace.strip().splitlines()[-1] if stacktrace.strip() else ""
    exc_type, sep, message = last.partition(":")
    if exc_type and " " not in exc_type.strip():
        attrs["exception.type"] = exc_type.strip()
        if sep:
            attrs["exception.message"] = _coerce(message.strip())
    return attrs


def to_otel_shape(record: logging.LogRecord) -> logging.LogRecord:
    """A copy of ``record`` shaped for the OTel log data model (see module doc)."""
    clone = copy.copy(record)
    fields = vars(clone)
    if not isinstance(record.msg, dict):
        # A foreign line has no event dict: the context it was made in is here.
        for key, value in (fields.get(LOG_CONTEXT_ATTR) or {}).items():
            fields.setdefault(key, _coerce(value))
    for name in _PLUMBING_ATTRS:
        fields.pop(name, None)
    if fields.get("request_id") == "-":  # the setup module's "no request" filler
        fields.pop("request_id")

    if not isinstance(record.msg, dict):
        return clone

    event = record.msg
    clone.msg = str(event.get("event", ""))
    clone.args = None
    for key, value in event.items():
        if key in _EVENT_KEYS_NOT_ATTRIBUTES or value is None:
            continue
        # A bound field must never overwrite the record's own attributes
        # (``name``, ``msg``, ``levelno`` …): namespace a colliding one.
        name = f"baselith.{key}" if key in _STANDARD_RECORD_ATTRS else key
        fields[name] = _coerce(value)
    stacktrace = event.get("exception")
    if isinstance(stacktrace, str) and stacktrace:
        fields.update(_exception_attributes(stacktrace))
    return clone


_classes: dict[type, type] = {}


def structured_handler_class[H: logging.Handler](base: type[H]) -> type[H]:
    """``base`` (an OTel ``LoggingHandler`` class) emitting :func:`to_otel_shape` records."""
    cached = _classes.get(base)
    if cached is not None:
        return cached

    def emit(self: Any, record: logging.LogRecord) -> None:
        try:
            shaped = to_otel_shape(record)
        except Exception:  # silent-ok: export the record unshaped rather than lose it
            shaped = record
        base.emit(self, shaped)

    cls: type[H] = type(f"Structured{base.__name__}", (base,), {"emit": emit})
    _classes[base] = cls
    return cls


__all__ = ["MAX_ATTRIBUTE_CHARS", "structured_handler_class", "to_otel_shape"]
