"""Async agent-run job.

Closes the async-agents gap: the queue machinery (RQ workers, TaskTracker,
dead-letter, webhooks) existed but no job could run an *agent request* —
only documents/indexing were enqueueable. This job executes one chat/agent
request on a worker, tracks its lifecycle in the TaskTracker (poll via
``GET /agent/status/{task_id}``), and emits a terminal webhook
(``agent.completed`` / ``agent.failed``) so callers can subscribe instead
of polling. Webhook delivery is best-effort — a webhook outage never fails
a finished run.

A run that pauses for human approval is neither: the job records the status
``awaiting_approval`` (its result carries ``run_id`` and ``pending_approval``)
and emits ``agent.awaiting_approval``. ``agent.completed`` keeps meaning the
run produced its answer.

Failure is terminal only on the last attempt. The scheduler enqueues with
RQ ``Retry`` (``TASK_QUEUE_DEFAULT_RETRY_COUNT``), so an attempt that raises
while the job still has ``retries_left`` is recorded as the non-terminal
``retrying`` status and emits no webhook; only the attempt that exhausts the
budget (or a job enqueued without retries) marks ``failed`` and emits
``agent.failed``. Otherwise a poller would see ``failed`` and stop while a
later retry completes the run.

The run finds the plugins the API has: they are started in the job's process
before it and stopped after it (:mod:`baselith.core.bootstrap.worker`).

Every attempt of a job is the same durable run: the run id is derived from the
RQ job id (:func:`agent_job_run_id`), so a retry resumes the run's checkpoint
— completed tool and LLM steps replay — instead of starting over, and the
idempotency ledger matches the effects the failed attempt already caused. A
retry of a run that already completed returns its recorded answer.

If the worker dies mid-run, the API's recovery sweep may finish the run
before (or instead of) an RQ retry. The run carries a completion notifier
(``completion_notify`` in its inputs), and the sweep calls
:func:`notify_resumed_run`: the TaskTracker and the terminal webhook are
updated exactly as a normal completion would. Delivery is at-least-once — a
later RQ retry of the same job returns the recorded answer and notifies again.

A run that *returned* a failure (the model was down, a cap was hit) fails the
job like one that raised. A refused request and a spent budget, which the
resumed run takes up where it left off, fail it for good at once: no retry can
end differently. So does a cancel or an administrator's stop: a retry would resume
the run somebody has just stopped.

A failure is reported only when nothing will run the job again: neither RQ
(:func:`_failure_is_final`) nor the recovery sweep. A job whose process was
killed cannot say so itself, see
:mod:`baselith.core.task_queue.jobs.agent_run_death`.
"""

from __future__ import annotations

import asyncio
from typing import Any

from rq import get_current_job
from rq.exceptions import NoSuchJobError
from rq.job import Job, JobStatus

from baselith.core.context import get_current_tenant_id
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.run_cancel import CANCELLED_ERROR
from baselith.core.orchestration.run_completion import COMPLETION_NOTIFY_KEY
from baselith.core.orchestration.run_failure import (
    BUDGET_EXCEEDED,
    REQUEST_REFUSALS,
)
from baselith.core.task_queue.job_loop import job_loop

logger = get_logger(__name__)

AGENT_COMPLETED_EVENT = "agent.completed"
AGENT_FAILED_EVENT = "agent.failed"
#: Failures a retry repeats: the request is refused again, the restored budget
#: is still spent, the run is still cancelled.
_FINAL_ERROR_CODES = REQUEST_REFUSALS | {BUDGET_EXCEEDED, CANCELLED_ERROR}
#: The run paused for human approval: not a completion, not a failure.
AGENT_AWAITING_APPROVAL_EVENT = "agent.awaiting_approval"


class AgentRunFailedError(RuntimeError):
    """The agent run ended in a failure it reported instead of raising.

    Attributes:
        code: The run's ``error_code``, or ``cancelled``.
    """

    def __init__(self, message: str, code: str | None) -> None:
        super().__init__(message or "agent run failed")
        self.code = code


def _reason(exc: BaseException) -> str:
    """What the job's owner reads: the run's own notice, else the kind of failure."""
    from baselith.core.orchestration.run_failure import failure_text

    return str(exc) if isinstance(exc, AgentRunFailedError) else failure_text(exc)


def _get_tracker() -> Any:
    from baselith.core.task_queue.status import get_task_tracker

    return get_task_tracker()


def _get_webhooks() -> Any:
    from baselith.core.webhooks.service import get_webhook_service

    return get_webhook_service()


async def _handle_chat(
    req: Any, run_id: str | None = None, extra_context: dict[str, Any] | None = None
) -> Any:
    from baselith.core.bootstrap.worker import activate_plugins
    from baselith.core.chat import chat_service

    # Every handler and tool the run can use comes from a plugin.
    await activate_plugins()
    return await chat_service.handle_chat_async(
        req, run_id=run_id, extra_context=extra_context
    )


def agent_job_run_id(job_id: str) -> str:
    """The durable run id shared by every attempt of the RQ job ``job_id``."""
    from baselith.core.orchestration.run_ids import derive_run_id

    return derive_run_id("agent-job", job_id)


async def _was_cancelled(run_id: str) -> bool:
    """Whether the run ended because somebody stopped it.

    Read from its checkpoint: the chat response calls a cancelled run failed.
    """
    from baselith.core.orchestration.checkpoint_factory import (
        get_default_checkpoint_store,
    )

    store = get_default_checkpoint_store()
    try:
        checkpoint = await store.load(run_id) if store is not None else None
    except Exception as exc:
        # The retry asks again, and does not resume a run it finds cancelled.
        logger.warning("run_checkpoint_unreadable run=%s error=%s", run_id, exc)
        return False
    return checkpoint is not None and checkpoint.error == CANCELLED_ERROR


def _failure_is_final(tracker: Any, task_id: str) -> bool:
    """Whether a failure found outside the job is the last word on it.

    It is not when the task already ended (completed, cancelled), nor while RQ
    holds another attempt: that attempt resumes the run and reports the outcome.
    """
    return not tracker.is_over(task_id) and not queue_holds(task_id)


def queue_holds(task_id: str) -> bool:
    """Whether RQ is running the job, or will run it (again)."""
    from baselith.core.task_queue import get_queue_redis_connection

    try:
        job = Job.fetch(task_id, connection=get_queue_redis_connection())
    except NoSuchJobError:
        return False
    # A tuple: older rq returns a plain string, equal to the member but not
    # found in a set of them.
    return job.get_status(refresh=False) in (
        JobStatus.QUEUED,
        JobStatus.SCHEDULED,
        JobStatus.DEFERRED,
        JobStatus.STARTED,
    )


async def report_failed_run(tracker: Any, task_id: str, error: str) -> None:
    """Mark the task failed and emit the terminal webhook."""
    await asyncio.to_thread(tracker.mark_failed, task_id, error)
    await _emit(AGENT_FAILED_EVENT, {"task_id": task_id, "error": error})


async def notify_resumed_run(spec: dict[str, Any], result: dict[str, Any]) -> None:
    """Report a run the recovery sweep finished, or gave up on, for a dead job.

    Registered as the ``task_queue.agent_run`` completion notifier (see
    :mod:`baselith.core.orchestration.run_completion`).
    """
    task_id = str(spec.get("task_id", ""))
    if not task_id:
        return
    tracker = _get_tracker()
    if result.get("awaiting_approval"):
        # Not terminal: the approval resume finishes it later.
        paused = _pause_payload(
            str(result.get("response", "")),
            dict(result.get("metadata") or {}),
            result.get("run_id"),
            result.get("pending_approval"),
        )
        await asyncio.to_thread(_mark_awaiting_approval, tracker, task_id, paused)
        await _emit(AGENT_AWAITING_APPROVAL_EVENT, {"task_id": task_id, **paused})
        return
    if result.get("error"):
        if await asyncio.to_thread(_failure_is_final, tracker, task_id):
            error = str(result.get("response", "agent run failed"))
            await report_failed_run(tracker, task_id, error)
        return
    payload = {
        "answer": result.get("response", ""),
        "metadata": dict(result.get("metadata") or {}),
    }
    await asyncio.to_thread(
        tracker.mark_completed,
        task_id,
        result=payload,
        message="Agent run completed (resumed by recovery)",
    )
    await _emit(AGENT_COMPLETED_EVENT, {"task_id": task_id, **payload})


def _pause_payload(
    answer: str, metadata: dict[str, Any], run_id: Any, pending: Any
) -> dict[str, Any]:
    """The task result of a run paused for approval (the answer is the notice)."""
    return {
        "answer": answer,
        "metadata": metadata,
        "awaiting_approval": True,
        "run_id": str(run_id) if run_id is not None else None,
        "pending_approval": dict(pending) if isinstance(pending, dict) else None,
    }


def _mark_awaiting_approval(
    tracker: Any, task_id: str, payload: dict[str, Any]
) -> None:
    """Record the paused run on the job: ``awaiting_approval``, with its run id."""
    from baselith.core.task_queue.status import TaskStatus

    tracker.set_status(
        task_id,
        TaskStatus.AWAITING_APPROVAL,
        message=f"Agent run {payload.get('run_id')} is awaiting approval",
        result=payload,
    )


async def _emit(event: str, data: dict[str, Any]) -> None:
    """Best-effort webhook: a webhook outage never fails a finished run.

    ``publish`` rides the transactional outbox when ``WEBHOOK_OUTBOX_ENABLED``
    is on, so a worker killed right after the run finished still has its
    terminal event delivered; otherwise it is the plain in-process emit.
    """
    try:
        # The worker and the recovery sweep both run with the job's tenant
        # bound. Without it ``publish`` falls back to ``default``: the owning
        # tenant's subscribers got nothing and the default tenant's got the
        # answer of every other tenant's run.
        await _get_webhooks().publish(event, data, tenant_id=get_current_tenant_id())
    except Exception as exc:
        logger.warning("agent_run_webhook_failed event=%s error=%s", event, exc)


def _retries_left(job: Any) -> int:
    """Retries RQ still holds for *job* after the running attempt.

    RQ decrements ``retries_left`` only after an attempt fails, so inside the
    job it counts the attempts still to come; ``None`` means no retry policy.
    """
    left = getattr(job, "retries_left", None) if job is not None else None
    return left if isinstance(left, int) and left > 0 else 0


def run_agent_task(
    query: str,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """Execute one agent request on a worker; return the answer payload.

    Args:
        query: The user query for the agent.
        conversation_id: Optional conversation to continue.

    Returns:
        ``{"answer": str, "metadata": dict}`` — also stored as the task
        result in the TaskTracker.

    Raises:
        AgentRunFailedError: The run ended in a failure it reported.
        Exception: Whatever the agent raised — RQ retries the job or, on the
            last attempt, records it failed (and the dead-letter machinery
            applies); the failure webhook is emitted first on that last
            attempt only.
    """
    job = get_current_job()
    job_id = job.id if job else "unknown"
    retries_left = _retries_left(job)
    tracker = _get_tracker()
    tracker.mark_started(job_id, f"Agent run: {query[:80]}")

    async def _run() -> dict[str, Any]:
        from baselith.core.models.chat import ChatRequest

        req = ChatRequest(query=query, conversation_id=conversation_id)
        run_id = agent_job_run_id(job_id)
        response = await _handle_chat(
            req,
            run_id=run_id,
            extra_context={
                COMPLETION_NOTIFY_KEY: {
                    "kind": "task_queue.agent_run",
                    "task_id": job_id,
                }
            },
        )
        if getattr(response, "error", False) is True:
            code = getattr(response, "error_code", None)
            if await _was_cancelled(run_id):
                code = CANCELLED_ERROR
            raise AgentRunFailedError(response.answer, code)
        if getattr(response, "awaiting_approval", False) is True:
            return _pause_payload(
                response.answer,
                dict(response.metadata or {}),
                response.run_id,
                response.pending_approval,
            )
        return {
            "answer": response.answer,
            "metadata": dict(response.metadata or {}),
        }

    _notify = _emit

    async def _run_and_notify() -> dict[str, Any]:
        nonlocal retries_left
        try:
            payload = await _run()
        except Exception as exc:
            if getattr(exc, "code", None) in _FINAL_ERROR_CODES:
                retries_left = 0
                if job is not None:
                    job.retries_left = 0  # RQ reads it from this same object
            if retries_left == 0:
                await _notify(
                    AGENT_FAILED_EVENT, {"task_id": job_id, "error": _reason(exc)}
                )
            raise
        paused = payload.get("awaiting_approval") is True
        event = AGENT_AWAITING_APPROVAL_EVENT if paused else AGENT_COMPLETED_EVENT
        await _notify(event, {"task_id": job_id, **payload})
        return payload

    with job_loop() as runner:
        try:
            result = runner.run(_run_and_notify())
        except Exception as exc:
            if retries_left:
                tracker.mark_retrying(job_id, _reason(exc), retries_left)
            else:
                tracker.mark_failed(job_id, _reason(exc))
            raise
        if result.get("awaiting_approval") is True:
            _mark_awaiting_approval(tracker, job_id, result)
        else:
            tracker.mark_completed(job_id, result=result, message="Agent run completed")
        # The result is out; what the run left in the background needs this loop.
        _finish_learning(runner)
    return result


def _finish_learning(runner: asyncio.Runner) -> None:
    """Let the message of this run be read for user memories before the loop closes."""
    from baselith.core.config.memory import get_user_memory_config

    config = get_user_memory_config()
    if not config.enabled:
        return
    from baselith.core.services.user_memory.background import drain_learning

    try:
        runner.run(drain_learning(config.timeout_seconds))
    except Exception as exc:  # the job itself succeeded
        logger.warning("user_memory_drain_failed: %s", type(exc).__name__)


__all__ = [
    "AGENT_AWAITING_APPROVAL_EVENT",
    "AGENT_COMPLETED_EVENT",
    "AGENT_FAILED_EVENT",
    "AgentRunFailedError",
    "agent_job_run_id",
    "notify_resumed_run",
    "report_failed_run",
    "run_agent_task",
]
