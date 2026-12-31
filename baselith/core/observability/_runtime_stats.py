"""Scrape-time gauges for state other subsystems already keep.

The database pool, the circuit breakers and the routed event bridges each keep
live numbers that answer "is this about to hurt": connections in use and
requests queued for one, whether a breaker is open, how long the head of a
bridge's outbound queue has waited. Until now they were readable only from
Python (``get_pool_stats()``, ``all_circuit_breaker_stats()``,
``RoutedEventBridge.status()``), so a saturated pool or a tripped breaker was
visible in a log line at best and in no alert at all.

They are exported by one custom collector (``_RuntimeStatsCollector`` in
:mod:`baselith.core.observability.metrics`) that reads those numbers **when
Prometheus scrapes** — no timer, no background task, no value kept between
scrapes, nothing running when nobody asks. This module is what the collector
calls; it is imported on the first scrape, never at startup.

Reading is passive by construction. A subsystem the process never imported
cannot hold a pool, a breaker or a bridge, so each source is looked up in
``sys.modules`` and skipped when absent: a scrape never imports psycopg, never
opens a pool and never touches the network.

Series (all gauges; every label is a fixed or operator-named value, never a
tenant, user or run id):

``baselith_db_pool_size{pool}``
    Connections the pool currently holds, idle or lent out.
``baselith_db_pool_in_use{pool}``
    Connections not idle in the pool: lent out, or being opened.
``baselith_db_pool_waiting{pool}``
    Requests queued for a connection right now. Sustained non-zero is
    saturation; it ends in ``TooManyRequests`` once ``DB_POOL_MAX_WAITING``
    is reached.
``baselith_db_pool_max_size{pool}``
    The configured ceiling (``DB_POOL_MAX_SIZE``), so ``in_use / max_size``
    needs no second source.
    ``pool`` is the pool's role: ``primary``, ``primary_async``, ``replica``,
    ``replica_async``. Only pools that were built appear.
``baselith_circuit_breaker_state{breaker}``
    ``0`` closed, ``1`` half-open, ``2`` open. ``breaker`` is the name given
    to ``get_circuit_breaker`` (a provider, ``vectorstore``, ``tool_ledger``,
    ``connector.<name>`` for a configured connector). Breakers built directly
    with ``CircuitBreaker(...)`` are not in the registry and are not exported.
``baselith_event_bridge_queued{bridge}``
    Events waiting in a :class:`~baselith.core.events.routed.RoutedEventBridge`'s
    outbound queue (accepted from the local bus, not yet appended to the stream).
``baselith_event_bridge_oldest_queued_age_seconds{bridge}``
    Seconds the head of that queue has waited; ``0`` when it is empty.
``baselith_event_bridge_healthy{bridge}``
    ``1`` while the bridge is running and appending and consuming without
    failures, ``0`` otherwise.

Multiprocess mode (``PROMETHEUS_MULTIPROC_DIR``): ``/metrics`` then serves a
registry rebuilt from the worker files, which has no place for a collector
that reads live in-process state — like the ``process_*`` series, these are
absent there. A scrape landing on one worker would report that worker's pool
alone, and the value would change with whichever worker answered.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator
from typing import Any

from prometheus_client.metrics_core import GaugeMetricFamily, Metric

from baselith.core.observability.logging import get_logger

__all__ = ["BREAKER_STATE_VALUES", "collect_runtime_stats"]

logger = get_logger(__name__)

#: ``baselith_circuit_breaker_state`` encoding, by ``CircuitState.value``.
BREAKER_STATE_VALUES: dict[str, int] = {"closed": 0, "half_open": 1, "open": 2}


def _loaded(module: str) -> Any | None:
    """The module when something already imported it, else ``None``.

    A scrape must not be the thing that imports a subsystem: it would pay the
    import cost on a request, and a process that never imported the subsystem
    has nothing of it to report.
    """
    return sys.modules.get(module)


def _pool_metrics() -> Iterator[Metric]:
    connection = _loaded("baselith.core.db.connection")
    if connection is None:
        return
    stats: dict[str, dict[str, int]] = connection.get_pool_stats()
    size = GaugeMetricFamily(
        "baselith_db_pool_size",
        "Connections the database pool holds, idle or lent out.",
        labels=["pool"],
    )
    in_use = GaugeMetricFamily(
        "baselith_db_pool_in_use",
        "Database pool connections not idle: lent out, or being opened.",
        labels=["pool"],
    )
    waiting = GaugeMetricFamily(
        "baselith_db_pool_waiting",
        "Requests queued for a database pool connection right now.",
        labels=["pool"],
    )
    max_size = GaugeMetricFamily(
        "baselith_db_pool_max_size",
        "Configured ceiling of the database pool (DB_POOL_MAX_SIZE).",
        labels=["pool"],
    )
    for role, counters in sorted(stats.items()):
        total = int(counters["pool_size"])
        size.add_metric([role], total)
        in_use.add_metric(
            [role], max(total - int(counters.get("pool_available", 0)), 0)
        )
        waiting.add_metric([role], int(counters.get("requests_waiting", 0)))
        max_size.add_metric([role], int(counters.get("pool_max", 0)))
    if size.samples:
        yield from (size, in_use, waiting, max_size)


def _breaker_metrics() -> Iterator[Metric]:
    breakers = _loaded("baselith.core.resilience.circuit_breaker")
    if breakers is None:
        return
    stats: dict[str, dict[str, str | int]] = breakers.all_circuit_breaker_stats()
    state = GaugeMetricFamily(
        "baselith_circuit_breaker_state",
        "Circuit breaker state: 0 closed, 1 half-open, 2 open.",
        labels=["breaker"],
    )
    for name, snapshot in sorted(stats.items()):
        value = BREAKER_STATE_VALUES.get(str(snapshot.get("state")))
        if value is not None:
            state.add_metric([name], value)
    if state.samples:
        yield state


def _bridge_metrics() -> Iterator[Metric]:
    routed = _loaded("baselith.core.events.routed")
    if routed is None:
        return
    queued = GaugeMetricFamily(
        "baselith_event_bridge_queued",
        "Events in a routed bridge's outbound queue, not yet appended.",
        labels=["bridge"],
    )
    age = GaugeMetricFamily(
        "baselith_event_bridge_oldest_queued_age_seconds",
        "Seconds the head of a routed bridge's outbound queue has waited.",
        labels=["bridge"],
    )
    healthy = GaugeMetricFamily(
        "baselith_event_bridge_healthy",
        "1 while a routed bridge is running without append or consume failures.",
        labels=["bridge"],
    )
    for bridge in routed.registered_routed_bridges():
        status = bridge.status()
        queued.add_metric([bridge.name], int(status["queued"]))
        age.add_metric([bridge.name], float(bridge.oldest_queued_age()))
        healthy.add_metric([bridge.name], 1 if status["healthy"] else 0)
    if queued.samples:
        yield from (queued, age, healthy)


_SOURCES: tuple[tuple[str, Callable[[], Iterator[Metric]]], ...] = (
    ("db_pool", _pool_metrics),
    ("circuit_breaker", _breaker_metrics),
    ("event_bridge", _bridge_metrics),
)


def collect_runtime_stats() -> Iterator[Metric]:
    """Read every source once and yield its gauge families. Never raises.

    A source that fails (a pool double that cannot report, a bridge torn down
    mid-read) costs its own series for that scrape and nothing else: one bad
    source must not turn into a failed scrape, which would drop every metric
    the process exports.

    Yields:
        One ``GaugeMetricFamily`` per series, for the sources that have
        something to report.
    """
    for name, source in _SOURCES:
        try:
            # Materialised here so a failure part-way through a source drops
            # that source whole instead of leaving half its families behind.
            families = list(source())
        except Exception:  # a scrape must survive a source that cannot report
            logger.debug(
                "runtime_stats_source_failed", extra={"source": name}, exc_info=True
            )
            continue
        yield from families
