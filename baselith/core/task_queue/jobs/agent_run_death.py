"""Close the task of an agent run whose job was killed.

A killed job cannot mark its own task, so a client polling
``GET /agent/status/{task_id}`` waited on ``running`` for good. The worker that
finds the job dead, with no attempt left, enqueues :func:`settle_dead_agent_run`
(see :mod:`baselith.core.task_queue.job_death`).

The recovery sweep may still finish the run, so the task is not failed while a
sweep has it: the sweep reports the outcome, or that it gave up. This job covers
the runs no sweep will ever report.
"""

from __future__ import annotations

from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.task_queue.job_loop import run_in_job_loop
from baselith.core.task_queue.jobs.agent_run import (
    agent_job_run_id,
    notify_resumed_run,
    report_failed_run,
)

logger = get_logger(__name__)


def _sweep_has_it(store: Any) -> bool:
    """Whether an API replica's sweep will end a run left ``running`` in ``store``."""
    from baselith.core.config.orchestration import get_orchestration_config
    from baselith.core.orchestration.checkpoint_factory import (
        auto_resume_enabled,
        is_durable_store,
    )

    # A memory store died with the job's process: no other process can see it.
    return is_durable_store(store) and (
        auto_resume_enabled(store)
        or get_orchestration_config().recovery_stale_sweep_enabled
    )


async def _settle(task_id: str, error: str, tracker: Any) -> str:
    from baselith.core.orchestration.checkpoint import STATUS_RUNNING
    from baselith.core.orchestration.checkpoint_factory import (
        initialize_default_checkpoint_store,
    )
    from baselith.core.orchestration.run_ids import recorded_outcome

    store = await initialize_default_checkpoint_store()
    run_id = agent_job_run_id(task_id)
    checkpoint = await store.load(run_id) if store is not None else None
    if checkpoint is not None:
        outcome = await recorded_outcome(checkpoint)
        if outcome is not None:  # it died between the answer and the status
            await notify_resumed_run({"task_id": task_id}, outcome)
            return "reported"
        if checkpoint.status == STATUS_RUNNING and _sweep_has_it(store):
            return "left_to_recovery"
        error = checkpoint.error or error
    await report_failed_run(tracker, task_id, error)
    return "failed"


def settle_dead_agent_run(task_id: str, error: str) -> str:
    """Give the task of a killed agent run its final status, if nobody else will.

    Args:
        task_id: Id of the dead job, which is the task's id.
        error: How the job died.

    Returns:
        ``"over"`` (it already had one), ``"reported"``, ``"left_to_recovery"``
        or ``"failed"``.
    """
    from baselith.core.task_queue.status import get_task_tracker

    tracker = get_task_tracker()
    outcome = (
        "over"
        if tracker.is_over(task_id)
        else run_in_job_loop(_settle(task_id, error, tracker))
    )
    logger.info("dead_agent_run_settled task=%s outcome=%s", task_id, outcome)
    return outcome


__all__ = ["settle_dead_agent_run"]
