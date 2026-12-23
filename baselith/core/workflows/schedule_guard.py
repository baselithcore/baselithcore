"""One replica per scheduled fire: the claim behind ``WorkflowScheduler``.

Every process with the scheduler on computes the same fire times from the same
cron expressions, so without coordination each of them runs every scheduled
workflow. :class:`RedisFireGuard` lets one of them win. Per workflow it keeps
two things in the cache Redis:

* a :class:`~baselith.core.resilience.distributed_lock.DistributedLock`, held
  (and renewed) while the run is going, so a workflow whose run is still going
  on one replica is not started on another;
* the instant up to which its fire times have been served, written before the
  run starts and kept after it ends. The lock alone would not do: replicas wake
  at different moments, and one that wakes after a short run has finished would
  find the lock free and run the same fire again.

A fire is served **at most once**. A replica that dies in the middle of a run
does not have that fire repeated elsewhere (the lock expires and the next fire
time is served as usual). When Redis cannot be reached nobody can tell whether a
fire was served, so the run waits for the next pass rather than risk being done
twice, and starts once when Redis is back.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from baselith.core.observability.logging import get_logger
from baselith.core.resilience.distributed_lock import DistributedLock

logger = get_logger(__name__)

__all__ = [
    "AlreadyServed",
    "FireClaim",
    "FireGuard",
    "RedisFireGuard",
    "build_fire_guard",
]

#: How long a crashed replica keeps a workflow to itself. A live one renews.
LOCK_TTL_MS = 60_000
#: How long the served-until mark outlives its write. It only has to outlast a
#: run and the slowest replica's next pass.
SERVED_TTL_MS = 7 * 24 * 3600 * 1000


@dataclass(frozen=True)
class AlreadyServed:
    """Another replica served this fire.

    Attributes:
        through: The instant up to which the fire times have been served.
    """

    through: datetime


class FireClaim(Protocol):
    """The right to run one fire of one workflow."""

    async def undo(self) -> None:
        """Hand the fire back: it was claimed but the run never started."""
        ...

    async def release(self) -> None:
        """Let another replica start the workflow's next fire."""
        ...


class FireGuard(Protocol):
    """Decides which replica runs a fire."""

    async def claim(
        self, workflow_id: str, fire_time: datetime, now: datetime
    ) -> FireClaim | AlreadyServed | None:
        """Ask to run the fire of ``workflow_id`` due at ``fire_time``.

        Args:
            workflow_id: The scheduled workflow.
            fire_time: The fire time that came due.
            now: The instant of the pass; every fire time up to it is served by
                this one run.

        Returns:
            The claim to run it, :class:`AlreadyServed`, or ``None`` when it has
            to stay due (its previous run is going elsewhere, or nobody can
            tell).
        """
        ...


class _RedisFireClaim:
    """A held lock plus the mark to restore if the run never starts."""

    def __init__(
        self, redis_client: Any, lock: DistributedLock, key: str, previous: str | None
    ) -> None:
        self._redis = redis_client
        self._lock = lock
        self._key = key
        self._previous = previous

    async def undo(self) -> None:
        try:
            if self._previous is None:
                await self._redis.delete(self._key)
            else:
                await self._redis.set(self._key, self._previous, px=SERVED_TTL_MS)
        except Exception as exc:
            logger.warning(
                "scheduled_fire_undo_failed", key=self._key, error=type(exc).__name__
            )

    async def release(self) -> None:
        await self._lock.release()


class RedisFireGuard:
    """:class:`FireGuard` over one Redis shared by the replicas."""

    def __init__(self, redis_client: Any, *, prefix: str = "baselithcore") -> None:
        """Initialize the guard.

        Args:
            redis_client: An ``redis.asyncio.Redis``-compatible client that
                returns ``str`` (``decode_responses=True``).
            prefix: Namespace of the deployment, so that two deployments on one
                Redis do not serve each other's fires.
        """
        self._redis = redis_client
        self._prefix = prefix

    async def claim(
        self, workflow_id: str, fire_time: datetime, now: datetime
    ) -> FireClaim | AlreadyServed | None:
        """See :meth:`FireGuard.claim`; a Redis failure answers ``None``."""
        key = f"{self._prefix}:workflow_schedule:served:{workflow_id}"
        lock = DistributedLock(
            self._redis,
            f"{self._prefix}:workflow_schedule:{workflow_id}",
            ttl_ms=LOCK_TTL_MS,
            auto_renew=True,
        )
        claimed = False
        try:
            if not await lock.acquire(blocking=False):
                return None
            previous = await self._redis.get(key)
            served = _parse(previous)
            if served is not None and served >= fire_time:
                return AlreadyServed(served)
            await self._redis.set(key, now.isoformat(), px=SERVED_TTL_MS)
            claimed = True
            return _RedisFireClaim(self._redis, lock, key, previous)
        except Exception as exc:
            logger.warning(
                "scheduled_fire_unclaimable",
                workflow_id=workflow_id,
                error=type(exc).__name__,
            )
            return None
        finally:
            if not claimed:
                await lock.release()


def _parse(value: str | None) -> datetime | None:
    """The stored instant, or ``None`` when there is none that can be read."""
    if value is None:
        return None
    try:
        served = datetime.fromisoformat(value)
    except ValueError:
        return None
    return served if served.tzinfo is not None else None


def build_fire_guard() -> FireGuard | None:
    """The guard for this deployment, or ``None`` when it has no shared Redis.

    Returns:
        A :class:`RedisFireGuard` when the cache backend is Redis. Otherwise
        ``None``: the scheduler then runs every fire itself, and only one
        process may have it on.
    """
    from baselith.core.config import get_storage_config

    storage = get_storage_config()
    if storage.cache_backend != "redis" or not storage.cache_redis_url:
        return None
    try:
        from baselith.core.cache.redis_cache import create_redis_client

        client = create_redis_client(storage.cache_redis_url, decode_responses=True)
    except Exception as exc:
        logger.warning("workflow_schedule_guard_unavailable", error=type(exc).__name__)
        return None
    return RedisFireGuard(client, prefix=storage.cache_redis_prefix)
