"""Admission control at enqueue: a depth cap per queue, an in-flight cap per tenant.

Without a cap, a producer that enqueues faster than the workers drain grows the
queue without bound, and every other tenant's jobs wait behind it. Two caps,
both off by default (``TASK_QUEUE_MAX_QUEUE_DEPTH`` and
``TASK_QUEUE_MAX_TENANT_INFLIGHT``), refuse the work at the door instead:

* **Queue depth** — the target queue already holds N waiting jobs. Capacity of
  the whole service: answered as *unavailable* (503).
* **Tenant in flight** — the tenant already has N jobs queued or running.
  Fairness: answered as *too many requests* (429).

Both carry a ``Retry-After``. The worker model is unchanged (one job per
process); this only decides what is let into the queue.

The per-tenant count is a Redis sorted set per tenant, ``job id -> deadline``.
A job is added at admission and removed when its status turns terminal
(:meth:`~baselith.core.task_queue.status.TaskTracker.set_status`); its deadline
is the latest moment it could still be running (timeout x attempts), after which
it stops counting. A job lost with its worker therefore cannot hold a slot for
longer than its own timeout. The add happens *before* the count, so two
concurrent enqueues can both be refused at the boundary but never both admitted
over it.
"""

from __future__ import annotations

import time
from typing import Any, Final

__all__ = [
    "REASON_QUEUE_FULL",
    "REASON_TENANT_BUSY",
    "TaskAdmissionError",
    "admit",
    "release",
]

REASON_QUEUE_FULL: Final = "queue_full"
REASON_TENANT_BUSY: Final = "tenant_busy"

#: Seconds a refused producer is told to wait.
RETRY_AFTER_SECONDS: Final = 5
_KEY_PREFIX: Final = "task:inflight:"
#: Margin on the deadline of a job (retry waits, queue pick-up).
_DEADLINE_MARGIN_SECONDS: Final = 3600


class TaskAdmissionError(RuntimeError):
    """The queue refused a job at the door.

    Attributes:
        reason: :data:`REASON_QUEUE_FULL` or :data:`REASON_TENANT_BUSY`.
        retry_after: Seconds the producer should wait before trying again.
    """

    def __init__(
        self, reason: str, message: str, *, retry_after: int = RETRY_AFTER_SECONDS
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.retry_after = retry_after


def _key(tenant_id: str) -> str:
    return f"{_KEY_PREFIX}{tenant_id}"


def admit(
    conn: Any,
    queue: Any,
    tenant_id: str | None,
    job_id: str,
    *,
    max_depth: int,
    max_tenant_inflight: int,
    timeout: int,
    attempts: int,
    now: float | None = None,
) -> bool:
    """Let a job in, or refuse it.

    Args:
        conn: The queue's synchronous Redis client.
        queue: The target RQ queue (its ``count`` is the waiting depth).
        tenant_id: The enqueuing tenant; ``None`` is not counted per tenant.
        job_id: The id the job will be enqueued under.
        max_depth: Waiting-job cap of the queue; 0 for none.
        max_tenant_inflight: Queued-or-running cap of the tenant; 0 for none.
        timeout: The job's timeout, seconds.
        attempts: Attempts the job may make (retries + 1).
        now: The clock (tests).

    Returns:
        ``True`` when the job was recorded against the tenant, so the caller
        must :func:`release` it if the enqueue then fails.

    Raises:
        TaskAdmissionError: A cap is reached.
    """
    if max_depth > 0 and int(queue.count) >= max_depth:
        raise TaskAdmissionError(
            REASON_QUEUE_FULL,
            f"queue '{getattr(queue, 'name', 'default')}' already holds "
            f"{max_depth} waiting jobs",
        )
    if max_tenant_inflight <= 0 or not tenant_id:
        return False
    moment = time.time() if now is None else now
    deadline = moment + max(timeout, 1) * max(attempts, 1) + _DEADLINE_MARGIN_SECONDS
    key = _key(tenant_id)
    pipe = conn.pipeline(transaction=True)
    pipe.zremrangebyscore(key, "-inf", moment)  # jobs past their own deadline
    pipe.zadd(key, {job_id: deadline})
    pipe.zcard(key)
    pipe.expire(key, int(deadline - moment) + _DEADLINE_MARGIN_SECONDS)
    held = pipe.execute()[2]
    if int(held) > max_tenant_inflight:
        conn.zrem(key, job_id)
        raise TaskAdmissionError(
            REASON_TENANT_BUSY,
            f"tenant already has {max_tenant_inflight} jobs queued or running",
        )
    return True


def release(conn: Any, tenant_id: str | bytes | None, job_id: str) -> None:
    """Stop counting ``job_id`` against its tenant (it ended, or never enqueued)."""
    if not tenant_id:
        return
    owner = tenant_id.decode() if isinstance(tenant_id, bytes) else tenant_id
    conn.zrem(_key(owner), job_id)
