"""
Task Status Tracking

Provides task status monitoring and persistence for RQ jobs.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, cast

from redis import Redis
from rq import get_current_job
from rq.job import Job

from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.auth.principal import AgentPrincipal

logger = get_logger(__name__)


class TaskStatus(str, Enum):
    """Task execution status."""

    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"
    #: Non-terminal: an attempt failed and RQ will run the job again.
    RETRYING = "retrying"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    #: The job ended with its run paused for human approval; the run (not the
    #: job) finishes after a decision and a resume.
    AWAITING_APPROVAL = "awaiting_approval"


_TERMINAL = frozenset({TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED})
#: Statuses after which the job no longer holds a worker: its tenant's
#: in-flight slot is released (a paused run waits on a human, not the queue).
_RELEASES_SLOT = _TERMINAL | {TaskStatus.AWAITING_APPROVAL}


def _tenant_cap_enabled() -> bool:
    """Whether ``TASK_QUEUE_MAX_TENANT_INFLIGHT`` asks for in-flight counting."""
    try:
        from baselith.core.config import get_task_queue_config

        return get_task_queue_config().max_tenant_inflight > 0
    except Exception:  # silent-ok: an unreadable config means no cap, as by default
        return False


@dataclass
class TaskInfo:
    """Task metadata and status information."""

    id: str
    name: str
    status: TaskStatus = TaskStatus.PENDING
    queue: str = "default"
    progress: float = 0.0
    message: str = ""
    result: Any | None = None
    error: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime | None = None
    completed_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        return {
            "id": self.id,
            "name": self.name,
            "status": self.status.value,
            "queue": self.queue,
            "progress": self.progress,
            "message": self.message,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat()
            if self.completed_at
            else None,
            "metadata": self.metadata,
        }


class TaskTracker:
    """
    Track task status in Redis.

    Provides real-time status updates and progress tracking.
    """

    PREFIX = "task:status:"

    def __init__(self, conn: Redis, ttl: int = 604800):
        """Initialize tracker with Redis connection."""
        self._conn = conn
        self.ttl = ttl

    def _key(self, task_id: str) -> str:
        """Get Redis key for task."""
        return f"{self.PREFIX}{task_id}"

    def set_status(
        self,
        task_id: str,
        status: TaskStatus,
        progress: float = 0.0,
        message: str = "",
        result: Any | None = None,
        error: str | None = None,
        tenant_id: str | None = None,
        principal: dict[str, Any] | None = None,
    ) -> None:
        """Update task status.

        Args:
            task_id: Job id the record belongs to.
            status: New lifecycle status.
            progress: Completion percentage.
            message: Human-readable status line.
            result: JSON-serialisable job result, stored when given.
            error: Failure description, stored when given.
            tenant_id: Owning tenant. Written once at enqueue time; later
                updates omit it and the hash keeps the original value, so
                :meth:`get_status_for_tenant` can refuse other tenants.
            principal: Who enqueued the job, as the job's metadata carries it.
                Written once, like ``tenant_id``, and never returned by a read:
                :meth:`get_status_for_caller` compares it with who is asking.
        """
        import json

        data: dict[str | bytes, bytes | float | int | str] = {
            "status": status.value,
            "progress": progress,
            "message": message,
            "updated_at": datetime.now(UTC).isoformat(),
        }
        if result is not None:
            data["result"] = json.dumps(result)
        if error is not None:
            data["error"] = error
        if tenant_id is not None:
            data["tenant_id"] = tenant_id
        if principal is not None:
            data["principal"] = json.dumps(principal, default=str)

        # One round-trip instead of two: this fires on every enqueue and on
        # every progress tick, and Redis has no atomic hset-with-TTL, so
        # pipelining is the correct collapse (same pattern as dead_letter.py).
        with self._conn.pipeline(transaction=False) as pipe:
            pipe.hset(self._key(task_id), mapping=data)
            pipe.expire(self._key(task_id), self.ttl)
            pipe.execute()
        if status in _RELEASES_SLOT and _tenant_cap_enabled():
            self._release_inflight(task_id)

    def _release_inflight(self, task_id: str) -> None:
        """The job ended: it stops counting against its tenant's in-flight cap."""
        from baselith.core.task_queue.admission import release

        try:
            # A synchronous client: redis-py types ``hget`` as sync-or-awaitable.
            tenant = cast(
                "str | bytes | None", self._conn.hget(self._key(task_id), "tenant_id")
            )
            release(self._conn, tenant, task_id)
        except (
            Exception
        ):  # silent-ok: the slot also expires with the job's own deadline
            logger.debug("inflight_release_failed task=%s", task_id, exc_info=True)

    def get_status(self, task_id: str) -> dict[str, Any] | None:
        """Get task status."""
        status = self._read(task_id)
        if status is not None:
            status.pop("principal", None)
        return status

    def _read(self, task_id: str) -> dict[str, Any] | None:
        """The stored record, who enqueued the job included."""
        import json

        # Mypy thinks hgetall might return Awaitable, but we are using sync Redis here
        data: dict[Any, Any] = self._conn.hgetall(self._key(task_id))  # type: ignore[assignment]
        if not data:
            return None

        result = {}
        for k, v in data.items():
            key = k.decode() if isinstance(k, bytes) else k
            val = v.decode() if isinstance(v, bytes) else v
            if key in ("result", "principal"):
                try:
                    result[key] = json.loads(val)
                except (ValueError, TypeError):  # not JSON: keep the raw value
                    result[key] = val
            elif key == "progress":
                result[key] = float(val)
            else:
                result[key] = val
        return result

    def get_status_for_tenant(
        self, task_id: str, tenant_id: str
    ) -> dict[str, Any] | None:
        """Get task status only if the record belongs to ``tenant_id``.

        The record is keyed by task id alone, so a bare :meth:`get_status`
        lets anyone who learns an id read another tenant's run. A record with
        no owner (written before tenants were recorded, or by a caller that
        never passed one) is refused too: fail closed, not open.

        Args:
            task_id: Job id to look up.
            tenant_id: Tenant of the caller asking.

        Returns:
            The status record, or ``None`` when it is unknown or owned by a
            different tenant — callers cannot tell the two apart.
        """
        status = self.get_status(task_id)
        if status is None or status.get("tenant_id") != tenant_id:
            return None
        return status

    def get_status_for_caller(
        self, task_id: str, tenant_id: str, caller: "AgentPrincipal | None"
    ) -> dict[str, Any] | None:
        """Get task status only if ``caller`` is who enqueued the job.

        The record holds the job's answer, so the tenant alone is not enough: a
        colleague is a stranger to it. The rule is the one of a durable run
        (:func:`~baselith.core.orchestration.checkpoint_principal.started_by`),
        which also refuses a job whose record names nobody.

        Args:
            task_id: Job id to look up.
            tenant_id: Tenant of the caller asking.
            caller: The authenticated caller. ``None`` only where the deployment
                authenticates nobody: such a caller reads the jobs that named
                nobody, and no other.

        Returns:
            The status record, or ``None`` when it is unknown or not the caller's.
        """
        status = self._read(task_id)
        if status is None or status.get("tenant_id") != tenant_id:
            return None
        principal = status.pop("principal", None)
        if caller is None or caller.user_id is None:
            named = principal is not None and (
                not isinstance(principal, dict) or principal.get("user_id") is not None
            )
            return None if named else status
        from baselith.core.orchestration.checkpoint_principal import started_by

        return status if started_by(principal, tenant_id, caller) else None

    def is_over(self, task_id: str) -> bool:
        """Whether the task already has a final status."""
        status = (self.get_status(task_id) or {}).get("status")
        return any(status == final.value for final in _TERMINAL)

    def mark_started(self, task_id: str, message: str = "Task started") -> None:
        """Mark task as started."""
        self.set_status(task_id, TaskStatus.RUNNING, progress=0.0, message=message)

    def update_progress(
        self,
        task_id: str,
        progress: float,
        message: str = "",
    ) -> None:
        """Update task progress."""
        self.set_status(task_id, TaskStatus.RUNNING, progress=progress, message=message)

    def mark_completed(
        self,
        task_id: str,
        result: Any | None = None,
        message: str = "Task completed",
    ) -> None:
        """Mark task as completed."""
        self.set_status(
            task_id,
            TaskStatus.COMPLETED,
            progress=100.0,
            message=message,
            result=result,
        )

    def mark_failed(self, task_id: str, error: str) -> None:
        """Mark task as failed."""
        self.set_status(task_id, TaskStatus.FAILED, message="Task failed", error=error)

    def mark_retrying(self, task_id: str, error: str, retries_left: int) -> None:
        """Record a failed attempt that the queue will retry (non-terminal).

        Args:
            task_id: Job id the record belongs to.
            error: Description of the attempt's failure.
            retries_left: Attempts the queue still has after this one.
        """
        self.set_status(
            task_id,
            TaskStatus.RETRYING,
            message=f"Attempt failed; retrying ({retries_left} left)",
            error=error,
        )


# Lazy singleton instance
_task_tracker: TaskTracker | None = None


def get_task_tracker() -> TaskTracker:
    """Get the global task tracker instance."""
    global _task_tracker
    if _task_tracker is None:
        from baselith.core.config import get_task_queue_config
        from baselith.core.task_queue import get_queue_redis_connection

        conn = get_queue_redis_connection()
        config = get_task_queue_config()
        _task_tracker = TaskTracker(conn, ttl=config.failure_ttl)
    return _task_tracker


# For backward compatibility
def __getattr__(name: str) -> Any:
    if name == "task_tracker":
        return get_task_tracker()
    raise AttributeError(f"module {__name__} has no attribute {name}")


def update_job_progress(progress: float, message: str = "") -> None:
    """
    Update progress of currently executing RQ job.

    Use this inside task functions to report progress.

    Example:
        def my_task():
            update_job_progress(25, "Processing step 1")
            # ... work ...
            update_job_progress(50, "Processing step 2")
    """
    job = get_current_job()
    if job:
        get_task_tracker().update_progress(job.id, progress, message)


def get_job_status(job_id: str) -> dict[str, Any] | None:
    """
    Get combined RQ job and tracker status.

    Returns RQ job info merged with tracker progress data.
    """
    from baselith.core.task_queue import get_queue_redis_connection

    conn = get_queue_redis_connection()

    try:
        job = Job.fetch(job_id, connection=conn)
    except Exception:
        logger.debug(f"RQ job {job_id} unavailable", exc_info=True)
        job = None

    tracker_status = get_task_tracker().get_status(job_id)

    if not job and not tracker_status:
        return None

    result: dict[str, Any] = {"id": job_id}

    if job:
        result.update(
            {
                "rq_status": job.get_status(),
                "enqueued_at": job.enqueued_at.isoformat() if job.enqueued_at else None,
                "started_at": job.started_at.isoformat() if job.started_at else None,
                "ended_at": job.ended_at.isoformat() if job.ended_at else None,
                "func_name": job.func_name,
                "origin": job.origin,
            }
        )

    if tracker_status:
        result.update(tracker_status)

    return result
