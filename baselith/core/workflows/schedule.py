"""In-process cron scheduling for workflow definitions.

``WorkflowScheduler`` keeps a registry of workflows carrying a cron
``schedule`` and executes the due ones through a ``WorkflowExecutor``.
Deterministic by design: time is injected via a clock override and ``due`` /
``run_due`` take an explicit ``now``. The class keeps no loop of its own;
callers may run :meth:`WorkflowScheduler.run_forever` as a task of their own.

Due runs start together, each as a task, instead of one after the other: six
due workflows of 50 ms took 306 ms in a pass, and a slow run delayed every
workflow behind it and the next pass. A workflow whose previous scheduled run is
still going is not started a second time (it stays due and starts when that one
ends, once however many fire times passed, as the serial pass did). When the
runtime has no free slot (:class:`~baselith.core.workflows.runtime.RuntimeBusyError`)
the run is not a failure: it is deferred to the next pass, and no ``on_failure``
event is emitted for it.

Several processes may schedule the same workflows when they share a
:class:`~baselith.core.workflows.schedule_guard.FireGuard`: each fire then runs
on one of them. Without one, every process runs every fire.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from baselith.core.observability.logging import get_logger
from baselith.core.task_queue.cron import CronExpression

from .builder import WorkflowDefinition
from .executor import ExecutionStatus, WorkflowResult
from .runtime import RuntimeBusyError

if TYPE_CHECKING:
    from .schedule_guard import FireGuard

logger = get_logger(__name__)

__all__ = ["SupportsWorkflowExecute", "WebhookEmitter", "WorkflowScheduler"]


class SupportsWorkflowExecute(Protocol):
    """Structural type for workflow executors (``WorkflowExecutor`` or mock)."""

    async def execute(
        self,
        workflow: WorkflowDefinition,
        initial_input: Any = None,
        checkpoint: Any = None,
    ) -> WorkflowResult:
        """Execute a workflow and return its result."""
        ...


class WebhookEmitter(Protocol):
    """Structural type for webhook services (``WebhookService`` or mock)."""

    async def emit(
        self, event_type: str, data: dict[str, Any], *, tenant_id: str = "default"
    ) -> list[Any]:
        """Emit an event to all subscribed endpoints."""
        ...


ExecutorFactory = Callable[[], SupportsWorkflowExecute]
Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


@dataclass
class _Entry:
    """A registered workflow with its parsed cron and next fire time."""

    workflow: WorkflowDefinition
    cron: CronExpression
    next_run_at: datetime
    #: The task of the run in flight, if any.
    running: asyncio.Task[WorkflowResult | None] | None = None


class WorkflowScheduler:
    """Registry and in-process runner for cron-scheduled workflows.

    Example:
        scheduler = WorkflowScheduler(executor, webhook_service=webhooks)
        scheduler.register(workflow)          # workflow.schedule required
        await scheduler.run_due(now)          # deterministic single pass
        task = asyncio.create_task(scheduler.run_forever(interval=30.0))
    """

    def __init__(
        self,
        executor: SupportsWorkflowExecute | ExecutorFactory,
        *,
        clock: Clock | None = None,
        webhook_service: WebhookEmitter | None = None,
        fire_guard: FireGuard | None = None,
    ) -> None:
        """Initialize the scheduler.

        Args:
            executor: A workflow executor, or a zero-argument factory
                returning one (resolved per run, useful for fresh executors).
            clock: Override returning the current UTC time; defaults to
                ``datetime.now(UTC)``. Used when ``now`` is not supplied and
                when computing the first fire time at registration.
            webhook_service: Optional webhook service used to emit a
                workflow's ``on_failure`` event when a scheduled run fails.
            fire_guard: Optional claim shared with the other processes that
                schedule the same workflows, so one of them runs each fire.
        """
        self._executor = executor
        self._clock: Clock = clock or _utc_now
        self._webhooks = webhook_service
        self._fire_guard = fire_guard
        self._entries: dict[str, _Entry] = {}
        self._tasks: set[asyncio.Task[WorkflowResult | None]] = set()

    def _resolve_executor(self) -> SupportsWorkflowExecute:
        """Return the executor, calling the factory when one was given."""
        if hasattr(self._executor, "execute"):
            return self._executor
        return self._executor()

    def register(self, workflow: WorkflowDefinition) -> datetime:
        """Register a workflow for scheduled execution.

        Args:
            workflow: A definition with a cron ``schedule`` set.

        Returns:
            The computed first fire time (UTC).

        Raises:
            ValueError: If the workflow has no ``schedule`` or it is not a
                valid cron expression.
        """
        if not workflow.schedule:
            raise ValueError(
                f"Workflow {workflow.id!r} has no schedule; set "
                "WorkflowDefinition.schedule to a cron expression first"
            )
        cron = CronExpression.parse(workflow.schedule)
        next_run_at = cron.next_after(self._clock())
        self._entries[workflow.id] = _Entry(
            workflow=workflow, cron=cron, next_run_at=next_run_at
        )
        logger.info(
            "workflow_scheduled",
            workflow_id=workflow.id,
            schedule=workflow.schedule,
            next_run_at=next_run_at.isoformat(),
        )
        return next_run_at

    def unregister(self, workflow_id: str) -> bool:
        """Remove a workflow from the schedule; returns whether it existed."""
        return self._entries.pop(workflow_id, None) is not None

    def next_run_at(self, workflow_id: str) -> datetime | None:
        """Return the next fire time for a registered workflow, if any."""
        entry = self._entries.get(workflow_id)
        return entry.next_run_at if entry else None

    def due(self, now: datetime | None = None) -> list[WorkflowDefinition]:
        """Return the workflows whose next fire time is at or before ``now``.

        Args:
            now: Reference instant (naive treated as UTC); defaults to the
                scheduler clock.
        """
        moment = _as_utc(now) if now is not None else self._clock()
        return [
            entry.workflow
            for entry in self._entries.values()
            if entry.next_run_at <= moment
        ]

    def start_due(
        self, now: datetime | None = None
    ) -> list[asyncio.Task[WorkflowResult | None]]:
        """Start every due workflow as a task and return at once.

        Each started workflow is rescheduled first, strictly after ``now``. One
        whose previous run is still going is left due and not started again.
        A task's result is ``None`` when nothing ran: the runtime had no free
        slot or the fire could not be claimed (the workflow is then due again,
        for the next pass), or another replica served it.

        Args:
            now: Reference instant (naive treated as UTC); defaults to the
                scheduler clock.

        Returns:
            The tasks started, in fire order.
        """
        moment = _as_utc(now) if now is not None else self._clock()
        due_entries = [
            entry for entry in self._entries.values() if entry.next_run_at <= moment
        ]
        started: list[asyncio.Task[WorkflowResult | None]] = []
        for entry in sorted(due_entries, key=lambda e: e.next_run_at):
            if entry.running is not None and not entry.running.done():
                continue
            fire_time = entry.next_run_at
            entry.next_run_at = entry.cron.next_after(moment)
            task = asyncio.ensure_future(self._fire(entry, fire_time, moment))
            entry.running = task
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            started.append(task)
        return started

    async def run_due(self, now: datetime | None = None) -> list[WorkflowResult]:
        """Execute every due workflow once, together, and reschedule each.

        Executor exceptions are contained per workflow (converted into a
        failed :class:`WorkflowResult`); a failed run emits the workflow's
        ``on_failure`` webhook event best-effort (emit errors are logged,
        never raised). A workflow the runtime had no free slot for is deferred
        to the next pass and is not in the result, nor is one that another
        replica runs.

        Args:
            now: Reference instant (naive treated as UTC); defaults to the
                scheduler clock.

        Returns:
            The results of the runs performed in this pass, in fire order.
        """
        outcomes = await asyncio.gather(*self.start_due(now))
        return [result for result in outcomes if result is not None]

    async def _fire(
        self, entry: _Entry, fire_time: datetime, moment: datetime
    ) -> WorkflowResult | None:
        """Run one due workflow, if this process is the one to do it."""
        if self._fire_guard is None:
            return await self._run_one(entry, fire_time)
        from .schedule_guard import AlreadyServed  # not loaded at boot

        workflow_id = entry.workflow.id
        claim = await self._fire_guard.claim(workflow_id, fire_time, moment)
        if claim is None:
            entry.next_run_at = min(entry.next_run_at, fire_time)
            logger.debug("scheduled_workflow_unclaimed", workflow_id=workflow_id)
            return None
        if isinstance(claim, AlreadyServed):
            # Counted from what was served, not from now: a fire time that came
            # due while the other replica was running is still to be served.
            entry.next_run_at = entry.cron.next_after(claim.through)
            return None
        try:
            result = await self._run_one(entry, fire_time)
            if result is None:
                await claim.undo()
            return result
        finally:
            await claim.release()

    async def _run_one(
        self, entry: _Entry, fire_time: datetime
    ) -> WorkflowResult | None:
        """Execute one workflow, containing errors and emitting on failure."""
        workflow = entry.workflow
        try:
            result = await self._resolve_executor().execute(workflow)
        except RuntimeBusyError:
            # No free slot is not a failed run: it is due again next pass.
            entry.next_run_at = min(entry.next_run_at, fire_time)
            logger.info("scheduled_workflow_deferred", workflow_id=workflow.id)
            return None
        except Exception as exc:
            logger.error(
                "scheduled_workflow_error", workflow_id=workflow.id, error=str(exc)
            )
            from .errors import error_text

            result = WorkflowResult(
                workflow_id=workflow.id,
                status=ExecutionStatus.FAILED,
                error=f"Scheduled run failed: {error_text(exc)}",
            )
        if result.status == ExecutionStatus.FAILED:
            await self._emit_failure(workflow, result)
        return result

    async def _emit_failure(
        self, workflow: WorkflowDefinition, result: WorkflowResult
    ) -> None:
        """Best-effort emission of the workflow's ``on_failure`` event."""
        if self._webhooks is None or not workflow.on_failure:
            return
        try:
            await self._webhooks.emit(
                workflow.on_failure,
                {
                    "workflow_id": workflow.id,
                    "workflow_name": workflow.name,
                    "schedule": workflow.schedule,
                    "status": result.status.value,
                    "error": result.error,
                },
            )
        except Exception as exc:
            logger.warning(
                "scheduled_workflow_webhook_error",
                workflow_id=workflow.id,
                event_type=workflow.on_failure,
                error=str(exc),
            )

    async def run_forever(self, interval: float = 30.0) -> None:
        """Start the due runs every ``interval`` seconds until cancelled.

        A thin loop for callers to run as a task of their own
        (``asyncio.create_task(scheduler.run_forever())``). A pass only
        *starts* runs, so a slow workflow never delays the next pass or the
        workflows beside it. Cancellation propagates between passes and
        cancels the runs still in flight.

        Args:
            interval: Seconds to sleep between passes.
        """
        try:
            while True:
                self.start_due(self._clock())
                await asyncio.sleep(interval)
        finally:
            running = list(self._tasks)
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
