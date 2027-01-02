"""Per-tool Prometheus metrics, with a bounded ``tool`` label.

Tool names are not ours to bound: an MCP server or a plugin brings as many as it
likes. The label admits the first :data:`MAX_TOOL_LABELS` distinct names this
process sees and reports every later one as ``other``.
"""

from __future__ import annotations

from typing import Final

from prometheus_client import Counter, Histogram

__all__ = [
    "MAX_TOOL_LABELS",
    "OTHER_TOOL",
    "UNKNOWN_TOOL",
    "record_tool_call",
    "tool_label",
]

#: Distinct tool names one process reports.
MAX_TOOL_LABELS: Final = 100
#: Label of every tool beyond the cap.
OTHER_TOOL: Final = "other"
#: Label of a tool the model asked for and nobody registered.
UNKNOWN_TOOL: Final = "unknown"

_MAX_LABEL_CHARS: Final = 64
_CATEGORIES: Final = frozenset(
    {"read_only", "mutating", "destructive", "external_side_effect"}
)

_admitted: set[str] = set()

TOOL_CALLS_TOTAL = Counter(
    "mas_tool_calls_total",
    "Tool calls that went through the orchestration controls, by how they ended "
    "(success, failure, refused, unknown).",
    ["tool", "category", "outcome"],
)
TOOL_CALL_DURATION_SECONDS = Histogram(
    "mas_tool_call_duration_seconds",
    "How long the tool calls that were made took.",
    ["tool"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 300.0),
)


def tool_label(name: str) -> str:
    """The bounded label value for the registered tool ``name``."""
    value = name[:_MAX_LABEL_CHARS]
    if value == UNKNOWN_TOOL or value in _admitted:
        return value
    if not value or len(_admitted) >= MAX_TOOL_LABELS:
        return OTHER_TOOL
    _admitted.add(value)
    return value


def record_tool_call(
    tool_name: str, category: str, outcome: str, duration_ms: float | None
) -> None:
    """Count one governed call.

    Args:
        tool_name: A registered tool, or :data:`UNKNOWN_TOOL`.
        category: Its autonomy category; anything else is reported as ``other``.
        outcome: How it ended.
        duration_ms: How long it ran, ``None`` when it was never made.
    """
    tool = tool_label(tool_name)
    kind = category if category in _CATEGORIES else "other"
    TOOL_CALLS_TOTAL.labels(tool=tool, category=kind, outcome=outcome).inc()
    if duration_ms is not None:
        TOOL_CALL_DURATION_SECONDS.labels(tool=tool).observe(duration_ms / 1000)
