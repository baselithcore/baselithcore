"""Metrics that were registered for several releases and incremented nowhere.

A label-less one exported a permanent 0, which a dashboard reads as "nothing
happened" rather than "nothing measures this". They are no longer registered
when :mod:`baselith.core.observability.metrics` is imported. Reading one from
that module still works until the removal release: the module's
``__getattr__`` calls :func:`resolve`, which warns on every access and
registers the collector on the first one.

The ``gen_ai_client_*`` metrics replace the LLM ones. The others have no
replacement metric; rerank and retrieval volume is counted by
``baselith_events_total{name="rerank.requests"}`` and
``{name="retrieval.requests"}`` (:mod:`baselith.core.observability.telemetry`).
"""

from __future__ import annotations

import threading
import warnings
from typing import Final

from prometheus_client import Counter, Histogram

from baselith.core.stability import _deprecation_message

__all__ = ["DEPRECATED_METRICS", "resolve"]

_MODULE: Final = "baselith.core.observability.metrics"
_DEPRECATED_SINCE: Final = "1.10"
_DEPRECATED_REMOVED_IN: Final = "2.0"
_DeprecatedSpec = tuple[
    type[Counter] | type[Histogram], str, str, tuple[str, ...], str | None
]
DEPRECATED_METRICS: Final[dict[str, _DeprecatedSpec]] = {
    "RERANK_REQUESTS_TOTAL": (
        Counter,
        "mas_rerank_requests_total",
        "Total number of rerank requests.",
        (),
        None,
    ),
    "RERANK_LATENCY_SECONDS": (
        Histogram,
        "mas_rerank_latency_seconds",
        "Distribution of reranker (CrossEncoder) latency.",
        (),
        None,
    ),
    "RERANK_CACHE_HIT_TOTAL": (
        Counter,
        "mas_rerank_cache_hit_total",
        "Total rerank cache hits.",
        (),
        None,
    ),
    "RERANK_CACHE_MISS_TOTAL": (
        Counter,
        "mas_rerank_cache_miss_total",
        "Total rerank cache misses.",
        (),
        None,
    ),
    "RETRIEVAL_LATENCY_SECONDS": (
        Histogram,
        "mas_retrieval_latency_seconds",
        "Distribution of retrieval latency.",
        (),
        None,
    ),
    "LLM_REQUESTS_TOTAL": (
        Counter,
        "mas_llm_requests_total",
        "Total number of LLM requests.",
        ("model", "operation"),
        "GEN_AI_OPERATION_DURATION",
    ),
    "LLM_TOKENS_TOTAL": (
        Counter,
        "mas_llm_tokens_total",
        "Total tokens consumed by LLM calls.",
        ("model", "token_type"),
        "GEN_AI_TOKEN_USAGE",
    ),
    "LLM_LATENCY_SECONDS": (
        Histogram,
        "mas_llm_latency_seconds",
        "Distribution of LLM request latency.",
        ("model",),
        "GEN_AI_OPERATION_DURATION",
    ),
    "PLUGIN_LOAD_TOTAL": (
        Counter,
        "mas_plugin_load_total",
        "Total number of plugins loaded.",
        ("plugin_name", "status"),
        None,
    ),
    "PLUGIN_CALL_LATENCY_SECONDS": (
        Histogram,
        "mas_plugin_call_latency_seconds",
        "Distribution of plugin call latency.",
        ("plugin_name", "operation"),
        None,
    ),
    "AGENT_STEPS_TOTAL": (
        Counter,
        "mas_agent_steps_total",
        "Total number of agent execution steps.",
        ("agent_type", "step_type"),
        None,
    ),
    "AGENT_TOOL_CALLS_TOTAL": (
        Counter,
        "mas_agent_tool_calls_total",
        "Total number of tool calls by agents.",
        ("agent_type", "tool_name"),
        None,
    ),
    "AUTH_REQUESTS_TOTAL": (
        Counter,
        "mas_auth_requests_total",
        "Total number of authentication requests.",
        ("method", "status"),
        None,
    ),
    "AUTH_TOKEN_VALIDATION_SECONDS": (
        Histogram,
        "mas_auth_token_validation_seconds",
        "Distribution of token validation latency.",
        ("method",),
        None,
    ),
}
_deprecated_built: dict[str, Counter | Histogram] = {}
_deprecated_lock = threading.Lock()


def resolve(name: str) -> Counter | Histogram:
    """Return a deprecated metric by its old constant name, with a warning.

    Args:
        name: The constant name, e.g. ``"LLM_REQUESTS_TOTAL"``.

    Returns:
        The collector, the same object on every call.

    Raises:
        AttributeError: When ``name`` is not a deprecated metric.
    """
    spec = DEPRECATED_METRICS.get(name)
    if spec is None:
        raise AttributeError(f"module {_MODULE!r} has no attribute {name!r}")
    kind, metric_name, documentation, labels, alternative = spec
    warnings.warn(
        _deprecation_message(
            f"{_MODULE}.{name}",
            _DEPRECATED_SINCE,
            _DEPRECATED_REMOVED_IN,
            f"{_MODULE}.{alternative}" if alternative else None,
        ),
        DeprecationWarning,
        # resolve <- metrics.__getattr__ <- the reader.
        stacklevel=3,
    )
    with _deprecated_lock:
        built = _deprecated_built.get(name)
        if built is None:
            built = kind(metric_name, documentation, list(labels))
            _deprecated_built[name] = built
        return built
