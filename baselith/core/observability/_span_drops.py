"""Counting the spans that were recorded and never reached the collector.

The SDK drops spans in silence, or with a log line: a full queue, a collector that
refuses a batch, a process that leaves before its last batch does. A trace with a
hole in it then looks like work that never happened. Each of them is counted in
``baselith_telemetry_spans_dropped_total`` instead, by ``reason``:

``queue_full``
    Spans end faster than they are sent (``OTEL_BSP_MAX_QUEUE_SIZE``).
``export_failed``
    The collector refused a batch, or did not answer within its retries.
``flush_timeout``
    The process of a job left with these still unsent.
"""

from __future__ import annotations

import threading
from typing import Any

__all__ = ["build_batch_processor", "count_unsent_spans"]


class _Ledger:
    """Spans handed to the exporter's queue and not yet accounted for."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending = 0
        self._closed = False

    def accepted(self) -> None:
        with self._lock:
            self._pending += 1

    def sent(self, count: int) -> None:
        with self._lock:
            self._pending -= count

    def dropped(self, count: int, reason: str) -> None:
        with self._lock:
            if self._closed:  # already counted as unsent
                return
            self._pending -= count
        _count(count, reason)

    def close(self) -> int:
        """What is still pending; nothing is counted after this."""
        with self._lock:
            self._closed = True
            return max(self._pending, 0)


_ledger: _Ledger | None = None


def _count(count: int, reason: str) -> None:
    from baselith.core.observability.metrics import TELEMETRY_SPANS_DROPPED_TOTAL

    if count > 0:
        TELEMETRY_SPANS_DROPPED_TOTAL.labels(reason=reason).inc(count)


class _CountingExporter:
    """An exporter that reports what became of each batch; the rest is delegated."""

    def __init__(self, exporter: Any, ledger: _Ledger) -> None:
        self._exporter = exporter
        self._ledger = ledger

    def __getattr__(self, name: str) -> Any:
        return getattr(self._exporter, name)

    def export(self, spans: Any) -> Any:
        from opentelemetry.sdk.trace.export import SpanExportResult

        try:
            result = self._exporter.export(spans)
        except Exception:
            self._ledger.dropped(len(spans), "export_failed")
            raise
        if result is SpanExportResult.SUCCESS:
            self._ledger.sent(len(spans))
        else:
            self._ledger.dropped(len(spans), "export_failed")
        return result


def build_batch_processor(exporter: Any) -> Any:
    """A ``BatchSpanProcessor`` over ``exporter`` whose losses are counted.

    Raises:
        ImportError: When the OpenTelemetry SDK is not installed.
    """
    global _ledger
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    ledger = _ledger = _Ledger()

    counting: Any = _CountingExporter(exporter, ledger)
    processor: Any = BatchSpanProcessor(counting)
    queue_span = processor.on_end

    def on_end(span: Any) -> None:
        if span.context and span.context.trace_flags.sampled:
            ledger.accepted()
            # The SDK makes room by dropping the oldest, and says so only in the log.
            # There is no public name for the queue: where it has moved, this one
            # reason goes uncounted.
            inner = getattr(processor, "_batch_processor", None)
            queue = getattr(inner, "_queue", None)
            if queue is not None and len(queue) == queue.maxlen:
                ledger.dropped(1, "queue_full")
        queue_span(span)

    processor.on_end = on_end
    return processor


def count_unsent_spans() -> int:
    """Count as dropped what this process is about to leave behind."""
    if _ledger is None:
        return 0
    unsent = _ledger.close()
    _count(unsent, "flush_timeout")
    return unsent
