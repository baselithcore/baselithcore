"""
Task Queue Package.

Interfaces and conveniences for the asynchronous background job system.
Enables asynchronous and scheduled task execution using Redis and RQ.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from baselith.core.config import get_task_queue_config
from baselith.core.task_queue.cron import CronExpression

if TYPE_CHECKING:
    # Imported where they are used: this package is on the API's import path
    # (the workflow scheduler reads its cron helper) and a ready API that
    # never enqueues a job has no use for redis-py's blocking pool or RQ.
    from redis import Redis
    from rq import Queue

# Global connection cache
_redis_conn: Redis | None = None

# How long a caller waits for a free pooled connection once the queue pool is
# at ``max_connections``.
_POOL_WAIT_SECONDS = 5.0


def get_queue_redis_connection() -> Redis:
    """Get Redis connection for task queue."""
    global _redis_conn
    if _redis_conn is None:
        from redis import BlockingConnectionPool, Redis

        config = get_task_queue_config()
        # Single source of truth for the queue URL: producers (this
        # connection) and consumers (baselith.core.task_queue.worker) MUST resolve the
        # same Redis database, or jobs are enqueued where no worker listens.
        url = config.get_redis_url()
        # Bound the connection pool so the queue can't exhaust Redis under load.
        # Blocking pool: at the cap an enqueue waits briefly for a released
        # connection instead of failing at once with "Too many connections".
        # Socket deadlines bound each command: a Redis that accepts the
        # connection and then stops answering would otherwise hang the caller
        # (often an HTTP request enqueueing a job) while it holds a pooled
        # connection. Safe for this pool because it is enqueue-side only — RQ
        # workers dequeue with a blocking BLPOP on a connection of their own
        # (baselith.core.task_queue.worker), which a read deadline would cut short. Do
        # not hand this connection to a Worker.
        pool = BlockingConnectionPool.from_url(
            url,
            max_connections=config.max_connections,
            timeout=_POOL_WAIT_SECONDS,
            health_check_interval=config.health_check_interval,
            socket_timeout=config.socket_timeout,
            socket_connect_timeout=config.socket_connect_timeout,
        )
        _redis_conn = Redis(connection_pool=pool)
    return _redis_conn


def get_queue(name: str = "default") -> Queue:
    """Get a queue by name."""
    from rq import Queue

    conn = get_queue_redis_connection()
    return Queue(name, connection=conn)


# Lazy import helper to avoid circular imports and allow proper initialization
def enqueue_task(*args, **kwargs):  # type: ignore[no-untyped-def]
    """
    Enqueue a task for immediate execution.
    Proxies to scheduler.enqueue_task wrapper.
    """
    from baselith.core.task_queue.scheduler import enqueue_task as _enqueue

    return _enqueue(*args, **kwargs)


def schedule_task(*args, **kwargs):  # type: ignore[no-untyped-def]
    """
    Schedule a task to run after a delay.
    Proxies to scheduler.schedule_task wrapper.
    """
    from baselith.core.task_queue.scheduler import schedule_task as _schedule

    return _schedule(*args, **kwargs)


# Backward compatibility - though discouraged to use directly
def __getattr__(name: str) -> Any:
    if name == "redis_conn":
        return get_queue_redis_connection()
    raise AttributeError(f"module {__name__} has no attribute {name}")


def get_dead_letter_queue():  # type: ignore[no-untyped-def]
    """Return the process-wide dead-letter queue (lazy import)."""
    from baselith.core.task_queue.dead_letter import get_dead_letter_queue as _get

    return _get()


__all__ = [
    "CronExpression",
    "enqueue_task",
    "get_dead_letter_queue",
    "get_queue",
    "get_queue_redis_connection",
    "schedule_task",
]
