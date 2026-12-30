"""The never-emitted ``mas_*`` metrics are deprecated, not silently removed.

``baselith.core.observability`` is a stable package, so the old constant names
keep working for a deprecation cycle: each access warns, and the collector is
registered on first access instead of at import.
"""

from __future__ import annotations

import pytest
from prometheus_client import Counter, Histogram

from baselith.core.observability import metrics
from baselith.core.observability._deprecated_metrics import DEPRECATED_METRICS

AUDITED_DEAD = {
    "RERANK_REQUESTS_TOTAL",
    "RERANK_LATENCY_SECONDS",
    "RERANK_CACHE_HIT_TOTAL",
    "RERANK_CACHE_MISS_TOTAL",
    "RETRIEVAL_LATENCY_SECONDS",
    "LLM_REQUESTS_TOTAL",
    "LLM_TOKENS_TOTAL",
    "LLM_LATENCY_SECONDS",
    "PLUGIN_LOAD_TOTAL",
    "PLUGIN_CALL_LATENCY_SECONDS",
    "AGENT_STEPS_TOTAL",
    "AGENT_TOOL_CALLS_TOTAL",
    "AUTH_REQUESTS_TOTAL",
    "AUTH_TOKEN_VALIDATION_SECONDS",
}


def test_every_audited_dead_metric_is_deprecated_and_out_of_all() -> None:
    assert set(DEPRECATED_METRICS) == AUDITED_DEAD
    assert not AUDITED_DEAD & set(metrics.__all__)
    for name in AUDITED_DEAD:
        assert name not in vars(metrics), f"{name} is still registered at import"


@pytest.mark.parametrize("name", sorted(AUDITED_DEAD))
def test_reading_a_deprecated_metric_warns_and_returns_one_collector(
    name: str,
) -> None:
    with pytest.warns(DeprecationWarning, match=rf"metrics\.{name} is deprecated"):
        first = getattr(metrics, name)
    with pytest.warns(DeprecationWarning):
        second = getattr(metrics, name)
    assert first is second
    assert isinstance(first, Counter | Histogram)
    assert first._name == DEPRECATED_METRICS[name][1].removesuffix("_total")


def test_the_warning_points_at_the_reader() -> None:
    with pytest.warns(DeprecationWarning) as record:
        metrics.LLM_REQUESTS_TOTAL  # the access is the test
    assert record[0].filename == __file__
    assert "GEN_AI_OPERATION_DURATION" in str(record[0].message)


def test_the_llm_error_counter_is_not_deprecated() -> None:
    # It is emitted now (by the tracer) and is the alert's numerator.
    assert "LLM_ERRORS_TOTAL" in metrics.__all__
    assert "LLM_ERRORS_TOTAL" in vars(metrics)


def test_an_unknown_attribute_still_raises() -> None:
    with pytest.raises(AttributeError, match="NOT_A_METRIC"):
        metrics.NOT_A_METRIC
    assert not hasattr(metrics, "NOT_A_METRIC")
