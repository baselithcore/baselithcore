"""Per-tool metrics: a tool's name becomes a label only within a bound."""

from __future__ import annotations

from typing import Any

import pytest
from prometheus_client import REGISTRY

from baselith.core.observability import tool_metrics
from baselith.core.orchestration.rate_limit import (
    ToolRateLimiter,
    ToolRateLimitExceededError,
)
from baselith.core.orchestration.step_record import note_rejected_call

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def fresh_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_metrics, "_admitted", set())
    monkeypatch.setattr(tool_metrics, "MAX_TOOL_LABELS", 2)


def _labels(metric: str) -> set[Any]:
    return {
        sample.labels.get("tool") or sample.labels.get("tool_name")
        for family in REGISTRY.collect()
        for sample in family.samples
        if sample.name == metric
    }


def test_names_beyond_the_bound_share_one_label() -> None:
    for name in ("bound_a", "bound_b", "bound_c", "bound_a"):
        tool_metrics.record_tool_call(name, "made-up", "success", 12.0)
    labels = _labels("mas_tool_calls_total")
    assert {"bound_a", "bound_b", "other"} <= labels and "bound_c" not in labels
    assert "bound_c" not in _labels("mas_tool_call_duration_seconds_count")


def test_a_name_the_model_made_up_is_never_a_label() -> None:
    note_rejected_call({}, "hallucinated_tool", "unknown_tool")
    labels = _labels("mas_tool_calls_total")
    assert "unknown" in labels and "hallucinated_tool" not in labels
    assert tool_metrics._admitted == set(), "it must not use up a place either"


def test_the_rate_limit_metric_has_the_same_bound() -> None:
    limiter = ToolRateLimiter(max_calls=1, window_seconds=60)
    for name in ("limited_a", "limited_b", "limited_c"):
        limiter.check(name, "external_side_effect")
        with pytest.raises(ToolRateLimitExceededError):
            limiter.check(name, "external_side_effect")
    from baselith.core.observability.metrics import TOOL_RATE_LIMITED_TOTAL

    metric = TOOL_RATE_LIMITED_TOTAL._name + "_total"
    assert "limited_c" not in _labels(metric) and "other" in _labels(metric)
