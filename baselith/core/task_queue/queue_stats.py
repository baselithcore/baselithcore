"""The state of the task queue as metrics, read when Prometheus scrapes the API.

A queue nobody serves makes no noise: the API goes on accepting work and answers
202. The process that would tell, the worker, is the one that is missing, so these
are served by the API (``GET /metrics``), from Redis:

``baselith_queue_stats_up``
    ``1`` when Redis answered, ``0`` when it did not. The series below are absent
    then: an old value would read as a healthy queue.
``baselith_queue_depth{queue}``
    Jobs waiting to be taken. Delayed jobs and the ones running are not in it.
``baselith_queue_oldest_job_age_seconds{queue}``
    How long the job at the head, the next to be taken, has waited; ``0`` when the
    queue is empty.
``baselith_queue_workers{queue}``
    Workers registered for the queue whose heartbeat has not expired. One that was
    killed disappears after RQ's own delay, up to eight minutes.
``baselith_queue_dead_letter_jobs``
    Jobs in the dead-letter queue, within its retention.

One read for all of them, in one script, at most once in :data:`CACHE_SECONDS` and
with short deadlines: a Redis that does not answer costs a scrape two seconds, not
the scrape. The queues are the configured ones (``TASK_QUEUE_QUEUES``), so the label
has as many values as an operator named. Nothing is read, and there is no series,
where no queue is configured and this process never used one.
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Iterator
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from prometheus_client.registry import Collector

from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from prometheus_client.metrics_core import Metric

logger = get_logger(__name__)

__all__ = ["CACHE_SECONDS", "QueueStats", "QueueStatsCollector", "read_queue_stats"]

#: Scrapes closer than this share one read.
CACHE_SECONDS = 5.0
#: Deadline of the connect, and again of the read.
_TIMEOUT_S = 1.0

#: RQ's keys: a list of job ids (taken from the left), a hash per job, and per queue
#: the set of its workers, each the name of a key that expires with its heartbeat.
_READ = """
local queues = {}
for i = 2, #ARGV do
  local waiting = 'rq:queue:' .. ARGV[i]
  local head = redis.call('LINDEX', waiting, 0)
  local since = head and redis.call('HGET', 'rq:job:' .. head, 'enqueued_at')
  local workers = 0
  for _, worker in ipairs(redis.call('SMEMBERS', 'rq:workers:' .. ARGV[i])) do
    workers = workers + redis.call('EXISTS', worker)
  end
  queues[i - 1] = {redis.call('LLEN', waiting), since or '', workers}
end
return {queues, redis.call('ZCOUNT', KEYS[1], ARGV[1], '+inf')}
"""


@dataclass(frozen=True)
class QueueStats:
    """One queue at the moment it was read."""

    depth: int
    oldest_age_seconds: float
    workers: int


@dataclass
class _Snapshot:
    """What the last read found; ``queues`` is ``None`` when Redis did not answer."""

    taken_at: float
    queues: dict[str, QueueStats] | None = None
    dead_letters: int = 0


@dataclass
class _Cache:
    lock: threading.Lock = field(default_factory=threading.Lock)
    connection: Any = None
    snapshot: _Snapshot | None = None


_cache = _Cache()


def _queue_in_use(config: Any) -> bool:
    """Whether this deployment has a queue, as far as this process can tell."""
    if config.redis_url or config.queue_redis_url:
        return True
    queue = sys.modules.get("baselith.core.task_queue")
    return getattr(queue, "_redis_conn", None) is not None


def _age(enqueued_at: bytes, now: datetime) -> float:
    """Seconds since RQ's timestamp; 0 when the job has none any more."""
    if not enqueued_at:
        return 0.0
    since = datetime.fromisoformat(enqueued_at.decode())
    if since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    return max((now - since).total_seconds(), 0.0)


def read_queue_stats(
    connection: Any, queues: list[str], *, retention_seconds: int = 0
) -> tuple[dict[str, QueueStats], int]:
    """Read every queue, and the number of dead letters, in one round trip.

    Args:
        connection: A synchronous Redis client, decoding nothing.
        queues: The queues to read.
        retention_seconds: Dead letters older than this are not counted, whether or
            not they were pruned yet; 0 counts them all.

    Returns:
        The state of each queue by name, and the dead letters.
    """
    horizon = str(time.time() - retention_seconds) if retention_seconds > 0 else "-inf"
    rows, dead_letters = connection.eval(
        _READ, 1, "baselithcore:dlq:index", horizon, *queues
    )
    now = datetime.now(UTC)
    return {
        name: QueueStats(int(depth), _age(since, now), int(workers))
        for name, (depth, since, workers) in zip(queues, rows, strict=True)
    }, int(dead_letters)


def _untraced() -> AbstractContextManager[Any]:
    """No span for the read: a scrape has no trace, so each would start its own."""
    utils = sys.modules.get("opentelemetry.instrumentation.utils")
    return nullcontext() if utils is None else utils.suppress_instrumentation()


def _snapshot(config: Any) -> _Snapshot:
    """The state now, or the one read less than :data:`CACHE_SECONDS` ago."""
    with _cache.lock:
        last = _cache.snapshot
        if last is not None and time.monotonic() - last.taken_at < CACHE_SECONDS:
            return last
        fresh = _Snapshot(time.monotonic())
        try:
            if _cache.connection is None:
                from redis import Redis

                # Not the pool producers use: its deadlines are longer than a scrape.
                _cache.connection = Redis.from_url(
                    config.get_redis_url(),
                    socket_connect_timeout=_TIMEOUT_S,
                    socket_timeout=_TIMEOUT_S,
                )
            with _untraced():
                fresh.queues, fresh.dead_letters = read_queue_stats(
                    _cache.connection,
                    list(config.queues),
                    retention_seconds=config.dlq_retention_seconds,
                )
        except Exception as exc:
            # The type alone: a connection error can quote the URL, password included.
            if last is None or last.queues is not None:
                logger.warning("queue_stats_unavailable", error=type(exc).__name__)
        fresh.taken_at = time.monotonic()
        _cache.snapshot = fresh
        return fresh


class QueueStatsCollector(Collector):
    """Serves the series of this module; for the registry of one scrape."""

    def describe(self) -> list[Metric]:
        """Declare no fixed names, so registering reads nothing."""
        return []

    def collect(self) -> list[Metric]:
        """Read the queue. Never raises: that would cost the scrape every series."""
        try:
            return list(_queue_metrics())
        except Exception as exc:
            logger.warning("queue_metrics_failed", error=type(exc).__name__)
            return []


def _queue_metrics() -> Iterator[Metric]:
    from prometheus_client.metrics_core import GaugeMetricFamily

    from baselith.core.config import get_task_queue_config

    config = get_task_queue_config()
    if not _queue_in_use(config):
        return
    snapshot = _snapshot(config)
    yield GaugeMetricFamily(
        "baselith_queue_stats_up",
        "1 when the task queue's Redis answered the last read.",
        value=0 if snapshot.queues is None else 1,
    )
    if snapshot.queues is None:
        return
    depth = GaugeMetricFamily(
        "baselith_queue_depth", "Jobs waiting to be taken.", labels=["queue"]
    )
    age = GaugeMetricFamily(
        "baselith_queue_oldest_job_age_seconds",
        "Seconds the next job to be taken has waited.",
        labels=["queue"],
    )
    workers = GaugeMetricFamily(
        "baselith_queue_workers",
        "Live workers registered for the queue.",
        labels=["queue"],
    )
    for name, stats in snapshot.queues.items():
        depth.add_metric([name], stats.depth)
        age.add_metric([name], stats.oldest_age_seconds)
        workers.add_metric([name], stats.workers)
    yield from (depth, age, workers)
    yield GaugeMetricFamily(
        "baselith_queue_dead_letter_jobs",
        "Jobs in the dead-letter queue.",
        value=snapshot.dead_letters,
    )
