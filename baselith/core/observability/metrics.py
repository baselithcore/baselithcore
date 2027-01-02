"""
Core Observability Metrics Module.

Provides Prometheus metrics for monitoring the baselith-core.
All metrics use the 'mas_' prefix (Baselith-Core).
"""

from __future__ import annotations

from collections.abc import Iterable

from prometheus_client import REGISTRY, Counter, Gauge, Histogram
from prometheus_client.metrics_core import Metric
from prometheus_client.registry import Collector

from baselith.core.observability._multiproc import ensure_multiprocess_dir
from baselith.core.observability.metric_context import (
    ExemplarHistogram,
    TenantLabeledCounter,
)

# Before the first metric exists: prometheus_client opens its mmap file when a
# metric is created and, with PROMETHEUS_MULTIPROC_DIR pointing at a directory
# that is not there yet (a fresh container, an unmounted volume), dies with a
# bare FileNotFoundError. A no-op unless the multiprocess mode is configured.
ensure_multiprocess_dir()

# === Billing observers ===
USAGE_SINK_FAILURES_TOTAL = Counter(
    "mas_usage_sink_failures_total",
    "Billed-turn reports a registered usage sink failed to accept "
    "(a lost ledger write, surfaced per sink).",
    ["sink"],
)

# === Logging ===
LOG_RECORDS_TOTAL = Counter(
    "mas_log_records_total",
    "Log records emitted, by level — volume/error-rate signal independent "
    "of any log viewer's retention window.",
    ["level"],
)

# === Chat Metrics ===
CHAT_REQUESTS_TOTAL = Counter(
    "mas_chat_requests_total",
    "Total number of chat requests received.",
    ["route"],
)
CHAT_REQUEST_LATENCY_SECONDS = Histogram(
    "mas_chat_request_latency_seconds",
    "Distribution of chat request latency.",
    ["route"],
)
CHAT_REQUEST_ERRORS_TOTAL = Counter(
    "mas_chat_request_errors_total",
    "Total number of failed chat requests.",
    ["route", "reason"],
)

# === Indexing Metrics ===
INDEXING_RUNS_TOTAL = Counter(
    "mas_indexing_runs_total",
    "Total number of document indexing runs.",
    ["mode"],
)
INDEXING_DURATION_SECONDS = Histogram(
    "mas_indexing_duration_seconds",
    "Distribution of indexing duration.",
    ["mode"],
)
INDEXED_DOCUMENTS_TOTAL = Counter(
    "mas_indexed_documents_total",
    "Cumulative count of documents indexed.",
)
INDEXED_DOCUMENTS_GAUGE = Gauge(
    "mas_indexed_documents_current",
    "Current number of indexed documents available.",
)

# === LLM Metrics ===
# OTel Gen AI semantic-convention metrics (the standard names semconv-aware
# dashboards expect). Emitted from the LLM service call sites via
# baselith.core.services.llm._telemetry.record_genai_metrics, on calls that
# returned (a cache hit records nothing). The legacy ``mas_llm_requests``/
# ``tokens``/``latency`` names were never emitted and are deprecated (see the
# end of this module); ``mas_llm_errors_total`` below is the failure side.
# Wrapped in ``ExemplarHistogram``: each observation carries the active
# ``trace_id`` as an OpenMetrics exemplar, so a slow bucket in Grafana links
# straight to the trace that produced it. The proxy is transparent — the
# ``.labels(...).observe(...)`` call sites are unchanged.
# The provider label is ``gen_ai_provider_name`` (semconv attribute
# ``gen_ai.provider.name``); it replaced the deprecated ``gen_ai_system`` label
# in place — same position, same values, same cardinality — so positional
# ``.labels(provider, model, ...)`` callers need no change. Queries on the old
# label can bridge with ``label_replace`` (see the observability docs).
GEN_AI_TOKEN_USAGE = ExemplarHistogram(
    Histogram(
        "gen_ai_client_token_usage",
        "Tokens used per Gen AI client call (semconv gen_ai.client.token.usage).",
        ["gen_ai_provider_name", "gen_ai_request_model", "gen_ai_token_type"],
        buckets=(16, 64, 256, 1024, 4096, 16384, 65536, 262144),
    )
)
GEN_AI_OPERATION_DURATION = ExemplarHistogram(
    Histogram(
        "gen_ai_client_operation_duration_seconds",
        "Gen AI client call duration (semconv gen_ai.client.operation.duration).",
        ["gen_ai_provider_name", "gen_ai_request_model", "gen_ai_operation_name"],
        buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0),
    )
)
# USD cost per call, derived from baselith.core.models.pricing at emit time. Extension
# metric (no semconv name exists for cost yet); powers the Grafana cost panel.
#
# ``tenant`` answers *who* spent it — chargeback and abuse triage both need it —
# without unbounded cardinality: the label is resolved through
# ``METRICS_TENANT_LABEL_ALLOWLIST`` (listed tenants keep their id, everything
# else collapses to ``other``). ``TenantLabeledCounter`` back-fills the value
# from the ambient tenant context, so two-argument ``.labels(system, model)``
# call sites keep working unchanged.
GEN_AI_COST_USD = TenantLabeledCounter(
    Counter(
        "gen_ai_client_cost_usd_total",
        "Estimated USD cost of Gen AI client calls (from the pricing table).",
        ["gen_ai_provider_name", "gen_ai_request_model", "tenant"],
    )
)
# LLM calls that ended in an exception, after any fallback chain. Emitted by
# baselith.core.observability._llm_error_metric from the tracer, when an
# exception leaves a ``chat`` span: every LLM call path runs inside one, so this
# sees every failure whether or not the trace is sampled. ``error_type`` is the
# exception class name (budget/quota refusals included, under their own names).
# Failures over failures + the duration histogram's ``_count`` is the error ratio.
LLM_ERRORS_TOTAL = Counter(
    "mas_llm_errors_total",
    "Total number of LLM errors.",
    ["model", "error_type"],
)
# A chain that quietly carries production traffic looks exactly like a healthy
# primary: the request still returns 200, and the only trace is a warning in a
# log nobody greps. This is the alertable signal — inference moving to another
# provider (often a local one, on whichever host happens to run it) is an
# operational event, not an implementation detail.
LLM_FALLBACK_SERVED_TOTAL = Counter(
    "mas_llm_fallback_served_total",
    "LLM calls answered by a fallback stage instead of the configured primary.",
    ["primary", "served_by", "path"],  # path: text/structured/messages/stream
)

# === Agent Metrics ===
# Emitted from baselith.core.orchestration.mixins._memory_write when the background
# memory-write backlog is full and a turn is not persisted.
MEMORY_WRITES_DROPPED_TOTAL = Counter(
    "mas_memory_writes_dropped_total",
    "Post-response memory writes dropped because the background backlog was "
    "full (the turn is not persisted to memory).",
)

# === Guardrail Metrics ===
# Emitted from baselith.core.orchestration.guard_pipeline (request in/out guards) and
# baselith.core.orchestration.rate_limit. Reasons are low-cardinality category slugs
# (pattern-family prefixes, moderation category), never raw content.
GUARDRAIL_BLOCKS_TOTAL = Counter(
    "mas_guardrail_blocks_total",
    "Requests/responses blocked by a guardrail layer.",
    ["layer", "reason"],
)
GUARDRAIL_REDACTIONS_TOTAL = Counter(
    "mas_guardrail_redactions_total",
    "Redactions applied to outbound responses, by layer.",
    ["layer"],
)
GUARDRAIL_LATENCY_SECONDS = Histogram(
    "mas_guardrail_latency_seconds",
    "Wall-clock cost of each guardrail layer per invocation.",
    ["layer"],
    buckets=(0.0005, 0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0),
)
TOOL_RATE_LIMITED_TOTAL = Counter(
    "mas_tool_rate_limited_total",
    "Tool invocations refused by the sliding-window rate limiter.",
    ["tool_name"],
)

# === Feedback Metrics ===
FEEDBACK_RECEIVED_TOTAL = Counter(
    "mas_feedback_total",
    "Total feedback received by sentiment.",
    ["sentiment"],
)

# === Online Evaluation Metrics ===
# Emitted from baselith.core.evaluation.service on sampled production flows.
# ``intent`` is capped (EVAL_ONLINE_MAX_INTENTS distinct values, the rest are
# ``other``); ``source`` is ``checks`` (deterministic, no LLM) or ``judge``.
EVAL_ONLINE_SAMPLES_TOTAL = Counter(
    "mas_eval_online_samples_total",
    "Production flows sampled for online evaluation.",
    ["intent"],
)
EVAL_ONLINE_SCORE = Histogram(
    "mas_eval_online_score",
    "Online evaluation score (0-1) of sampled flows.",
    ["intent", "source"],
    buckets=(0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0),
)
EVAL_ONLINE_QUALITY_TOTAL = Counter(
    "mas_eval_online_quality_total",
    "Online evaluation verdicts by quality level.",
    ["intent", "source", "quality"],
)
EVAL_ONLINE_FLAGS_TOTAL = Counter(
    "mas_eval_online_flags_total",
    "Deterministic online check failures (empty, too_short, refusal, "
    "guard_blocked, ungrounded).",
    ["intent", "flag"],
)
EVAL_ONLINE_FAILURES_TOTAL = Counter(
    "mas_eval_online_failures_total",
    "Online evaluation steps that raised (checks, judge, store, retention).",
    ["stage"],
)
EVAL_ONLINE_DROPPED_TOTAL = Counter(
    "mas_eval_online_dropped_total",
    "Sampled flows dropped before evaluation (queue full).",
    ["reason"],
)
# ``livemax``: each worker monitors its own traffic, so an intent counts as
# degraded while any live worker sees it degraded.
EVAL_ONLINE_DEGRADED = Gauge(
    "mas_eval_online_degraded",
    "1 while the rolling quality monitor holds an intent degraded.",
    ["intent", "source"],
    multiprocess_mode="livemax",
)

# === HTTP Server Metrics (RED: Rate, Errors, Duration) ===
# Emitted by ``baselith.core.middleware.http_metrics.HTTPMetricsMiddleware``. Names follow
# the de-facto Prometheus HTTP convention (``http_requests_total`` /
# ``http_request_duration_seconds``) so standard SLO/alert rules and community
# dashboards apply unchanged. The ``route`` label is the low-cardinality path
# *template* (e.g. ``/api/plugins/{plugin_name}``), never the raw URL.
HTTP_REQUESTS_TOTAL = Counter(
    "http_requests_total",
    "Total HTTP requests handled by the API.",
    ["method", "route", "status"],
)
HTTP_REQUEST_DURATION_SECONDS = ExemplarHistogram(
    Histogram(
        "http_request_duration_seconds",
        "HTTP request latency (seconds).",
        ["method", "route"],
        buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
    )
)
# ``livesum``: in multiprocess mode the in-flight total is the sum over the
# workers that are alive. The default (``all``) kept one ``pid``-labelled series
# per worker that ever ran, so a recycled worker's last value (requests that
# ended with it) stayed in the exposition for good and the series count grew
# with every restart. A dead worker's file is dropped by
# ``baselith.core.observability._multiproc.reap_dead_worker_gauges``. Outside
# multiprocess mode the mode is ignored.
HTTP_REQUESTS_IN_PROGRESS = Gauge(
    "http_requests_in_progress",
    "In-flight HTTP requests currently being served.",
    ["method"],
    multiprocess_mode="livesum",
)

# === Update notices ===
# Set from baselith.core.plugin_updates.metrics.publish_update_metrics: every known
# (component, security) series is written on each check, 1 while an update is
# available and 0 once it is not. ``component`` is ``core`` or ``plugin:<name>``.
# Series are never removed: in multiprocess mode ``remove()`` does not touch the
# mmap files, so a removed series would keep exporting its last 1. ``mostrecent``
# makes the newest write across the workers' files win, so a recycled worker's
# fresh 0 supersedes the dead worker's stale 1 without anyone calling
# ``mark_process_dead`` (nothing here does; a live-only mode would need it).
# Every worker publishes the same value, so two workers never sum. Outside
# multiprocess mode the mode is ignored.
UPDATE_AVAILABLE = Gauge(
    "baselith_update_available",
    "1 while a framework or plugin update is available.",
    ["component", "security"],
    multiprocess_mode="mostrecent",
)

# One-click update runs, read from the run store by a sweep in the web tier
# (the updater process itself is not scraped). ``subject`` is ``core`` or
# ``plugin:<name>``; ``outcome`` is the terminal state the run reached.
UPDATE_RUN_TOTAL = Counter(
    "baselith_update_run_total",
    "Finished one-click update runs, counted once each across workers.",
    ["subject", "outcome"],
)
UPDATE_RUN_INFLIGHT_AGE = Gauge(
    "baselith_update_run_inflight_age_seconds",
    "Seconds since the in-flight run of a subject last changed state (0: none).",
    ["subject"],
    multiprocess_mode="mostrecent",
)
UPDATE_ROLLBACK_FAILED = Gauge(
    "baselith_update_rollback_failed_runs",
    "Runs of a subject that ended rollback_failed and wait for an operator.",
    ["subject"],
    multiprocess_mode="mostrecent",
)


# === Webhook outbox ===
# Published by the relay from a COUNT on the store, so it is not a scrape-time
# read. Every relay sees the same table and writes the same value.
WEBHOOK_OUTBOX_ROWS = Gauge(
    "baselith_webhook_outbox_rows",
    "Webhook outbox rows: pending delivery, or parked as dead.",
    ["state"],
    multiprocess_mode="mostrecent",
)


# === Run-events bridge ===
# Set by baselith.core.orchestration.run_events_bridge as it works, not read at
# scrape time, so they are also there in multiprocess mode. A worker counts as
# disconnected while any live one is (``livemin``).
RUN_EVENTS_BRIDGE_OUTBOX = Gauge(
    "baselith_run_events_bridge_outbox_events",
    "Run events waiting to be sent to Redis.",
    multiprocess_mode="livesum",
)
RUN_EVENTS_BRIDGE_DROPPED_TOTAL = Counter(
    "baselith_run_events_bridge_dropped_total",
    "Run events the Redis bridge did not carry, by reason.",
    ["reason"],  # outbox_full / outcome_displaced / shutdown / malformed
)
RUN_EVENTS_BRIDGE_CONNECTED = Gauge(
    "baselith_run_events_bridge_connected",
    "1 while Redis answers the bridge (publish) or its subscription is open (listen).",
    ["direction"],  # publish / listen
    multiprocess_mode="livemin",
)


# === Tracing ===
# Emitted from baselith.core.observability._span_drops, which lists the reasons.
TELEMETRY_SPANS_DROPPED_TOTAL = Counter(
    "baselith_telemetry_spans_dropped_total",
    "Spans recorded that never reached the collector, by reason.",
    ["reason"],  # queue_full / export_failed / flush_timeout
)


# === Live runtime state, read at scrape time ===
# Database pool, circuit-breaker and routed-event-bridge numbers that those
# subsystems already keep. Computed when Prometheus scrapes and not before: no
# timer, no value stored between scrapes. The series, their labels and why they
# vanish under PROMETHEUS_MULTIPROC_DIR are in
# baselith.core.observability._runtime_stats, which is imported on the first
# scrape only, so registering the collector adds nothing to the startup path.
class _RuntimeStatsCollector(Collector):
    """Custom collector that defers every read to the first scrape."""

    def describe(self) -> list[Metric]:
        """Declare no fixed names, so registering never calls :meth:`collect`.

        Without ``describe`` the registry would call ``collect`` to learn the
        names, importing the stats module and reading every source at startup.
        """
        return []

    def collect(self) -> Iterable[Metric]:
        """Read the live sources; see ``_runtime_stats.collect_runtime_stats``."""
        from baselith.core.observability._runtime_stats import collect_runtime_stats

        return collect_runtime_stats()


REGISTRY.register(_RuntimeStatsCollector())


__all__ = [
    "UPDATE_AVAILABLE",
    "UPDATE_ROLLBACK_FAILED",
    "UPDATE_RUN_INFLIGHT_AGE",
    "UPDATE_RUN_TOTAL",
    "WEBHOOK_OUTBOX_ROWS",
    "TELEMETRY_SPANS_DROPPED_TOTAL",
    # Logging
    "LOG_RECORDS_TOTAL",
    # Chat
    "CHAT_REQUESTS_TOTAL",
    "CHAT_REQUEST_LATENCY_SECONDS",
    "CHAT_REQUEST_ERRORS_TOTAL",
    # Indexing
    "INDEXING_RUNS_TOTAL",
    "INDEXING_DURATION_SECONDS",
    "INDEXED_DOCUMENTS_TOTAL",
    "INDEXED_DOCUMENTS_GAUGE",
    # LLM (OTel Gen AI semconv + cost extension)
    "GEN_AI_TOKEN_USAGE",
    "GEN_AI_OPERATION_DURATION",
    "GEN_AI_COST_USD",
    "LLM_ERRORS_TOTAL",
    "LLM_FALLBACK_SERVED_TOTAL",
    # Agent
    "MEMORY_WRITES_DROPPED_TOTAL",
    # Feedback
    "FEEDBACK_RECEIVED_TOTAL",
    # Online evaluation
    "EVAL_ONLINE_SAMPLES_TOTAL",
    "EVAL_ONLINE_SCORE",
    "EVAL_ONLINE_QUALITY_TOTAL",
    "EVAL_ONLINE_FLAGS_TOTAL",
    "EVAL_ONLINE_FAILURES_TOTAL",
    "EVAL_ONLINE_DROPPED_TOTAL",
    "EVAL_ONLINE_DEGRADED",
    # HTTP (RED)
    "HTTP_REQUESTS_TOTAL",
    "HTTP_REQUEST_DURATION_SECONDS",
    "HTTP_REQUESTS_IN_PROGRESS",
]


def __getattr__(name: str) -> Counter | Histogram:
    """Resolve a deprecated, never-emitted metric (warns; registers on first use).

    Args:
        name: The attribute being read.

    Returns:
        The collector, the same object on every access.

    Raises:
        AttributeError: When ``name`` is not a deprecated metric either.
    """
    if name.startswith("__"):
        # ``from metrics import X`` probes ``__path__`` (and tools probe other
        # dunders): answering those must not load the deprecated registry,
        # which would put it on every importer's startup path.
        raise AttributeError(name)
    from baselith.core.observability._deprecated_metrics import resolve

    return resolve(name)
