"""A span that never reached the collector is counted, once, with its reason."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExportResult
from opentelemetry.sdk.trace.sampling import Decision, Sampler, SamplingResult

from baselith.core.observability import _span_drops
from baselith.core.observability.metrics import TELEMETRY_SPANS_DROPPED_TOTAL

pytestmark = [pytest.mark.unit]

REASONS = ("queue_full", "export_failed", "flush_timeout")


class _RecordOnly(Sampler):
    """Spans the process keeps for itself: the SDK never sends them."""

    def should_sample(self, *_: Any, **__: Any) -> SamplingResult:
        return SamplingResult(Decision.RECORD_ONLY)

    def get_description(self) -> str:
        return "record only"


class _Collector:
    """An exporter whose answer a test decides."""

    def __init__(self, answer: Callable[[], SpanExportResult]) -> None:
        self.answer = answer
        self.received = 0

    def export(self, spans: Any) -> SpanExportResult:
        result = self.answer()
        if result is SpanExportResult.SUCCESS:
            self.received += len(spans)
        return result

    def shutdown(self) -> None:
        """Nothing to close."""

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return True


@pytest.fixture(autouse=True)
def _slow_batches(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Batches leave on a flush only, and the queue holds four spans."""
    monkeypatch.setenv("OTEL_BSP_SCHEDULE_DELAY", "60000")
    monkeypatch.setenv("OTEL_BSP_MAX_QUEUE_SIZE", "4")
    monkeypatch.setenv("OTEL_BSP_MAX_EXPORT_BATCH_SIZE", "4")
    monkeypatch.setattr(_span_drops, "_ledger", None)
    yield


@pytest.fixture
def dropped() -> Callable[[], dict[str, float]]:
    """What was dropped since the test began, by reason, without the zeros."""

    def now() -> dict[str, float]:
        return {
            reason: TELEMETRY_SPANS_DROPPED_TOTAL.labels(reason=reason)._value.get()
            for reason in REASONS
        }

    before = now()
    return lambda: {k: v - before[k] for k, v in now().items() if v != before[k]}


def _process(collector: _Collector, **kwargs: Any) -> tuple[Any, Any]:
    processor = _span_drops.build_batch_processor(collector)
    provider = TracerProvider(**kwargs)
    provider.add_span_processor(processor)
    return processor, provider.get_tracer("t")


def _end(tracer: Any, count: int) -> None:
    for _ in range(count):
        tracer.start_span("work").end()


def test_what_arrives_is_not_counted(dropped: Callable[[], dict[str, float]]) -> None:
    collector = _Collector(lambda: SpanExportResult.SUCCESS)
    processor, tracer = _process(collector)
    assert isinstance(processor, BatchSpanProcessor)

    _end(tracer, 3)
    processor.force_flush()

    assert collector.received == 3
    assert _span_drops.count_unsent_spans() == 0
    assert dropped() == {}


@pytest.mark.parametrize("raises", [False, True])
def test_a_refused_batch_is_counted(
    raises: bool, dropped: Callable[[], dict[str, float]]
) -> None:
    def refuse() -> SpanExportResult:
        if raises:
            raise OSError("no route to host")
        return SpanExportResult.FAILURE

    processor, tracer = _process(_Collector(refuse))
    _end(tracer, 3)
    processor.force_flush()

    assert dropped() == {"export_failed": 3}
    assert _span_drops.count_unsent_spans() == 0


def test_what_did_not_fit_in_the_queue_is_counted(
    dropped: Callable[[], dict[str, float]],
) -> None:
    """More spans than the queue holds, before anything is sent."""
    collector = _Collector(lambda: SpanExportResult.SUCCESS)
    processor = _span_drops.build_batch_processor(collector)
    # The SDK's own thread would empty the queue as soon as it holds a batch.
    processor._batch_processor._worker_awaken.set = lambda: None
    provider = TracerProvider()
    provider.add_span_processor(processor)

    _end(provider.get_tracer("t"), 7)

    assert dropped() == {"queue_full": 3}
    processor.force_flush()
    assert collector.received == 4


def test_what_a_process_leaves_behind_is_counted_once(
    dropped: Callable[[], dict[str, float]],
) -> None:
    """And not again as a failure, if the export gives up while it is leaving."""
    collector = _Collector(lambda: SpanExportResult.FAILURE)
    processor, tracer = _process(collector)
    _end(tracer, 3)

    assert _span_drops.count_unsent_spans() == 3
    processor.force_flush()

    assert dropped() == {"flush_timeout": 3}


def test_a_span_that_is_not_sampled_is_not_lost(
    dropped: Callable[[], dict[str, float]],
) -> None:
    _processor, tracer = _process(
        _Collector(lambda: SpanExportResult.FAILURE), sampler=_RecordOnly()
    )
    _end(tracer, 3)

    assert _span_drops.count_unsent_spans() == 0
    assert dropped() == {}


def test_without_an_exporter_there_is_nothing_to_count() -> None:
    assert _span_drops.count_unsent_spans() == 0
