"""Re-entering one interrupted run: the eligibility test and the resume itself.

Split out of :mod:`baselith.core.orchestration.recovery` for the module size cap.
"""

from __future__ import annotations

from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.checkpoint import STATUS_RUNNING, CheckpointStore
from baselith.core.orchestration.checkpoint_errors import CheckpointLeaseHeldError
from baselith.core.orchestration.checkpoint_lease import lease_is_live
from baselith.core.orchestration.checkpoint_projection import RunState
from baselith.core.orchestration.run_completion import notify_resumed_completion

logger = get_logger(__name__)

__all__ = ["resume_eligible", "resume_one"]


async def _process_as_tenant(orchestrator: Any, checkpoint: Any, run_id: str) -> Any:
    """Re-enter ``process(..., resume=True)`` bound to the run's tenant.

    The ambient tenant contextvar is set for the duration of the call (so
    tenant-scoped storage, memory and plugin seams see the right owner) and
    restored afterwards, success or failure — a sweep resumes many runs and
    must not leak one run's tenant into the next.
    """
    from baselith.core.context import reset_tenant_context, set_tenant_context

    tenant_id = getattr(checkpoint, "tenant_id", None)
    context: dict[str, Any] = {"tenant_id": tenant_id} if tenant_id else {}
    token = set_tenant_context(tenant_id) if tenant_id else None
    try:
        return await orchestrator.process(
            checkpoint.query or "",
            context=context,
            run_id=run_id,
            resume=True,
        )
    finally:
        if token is not None:
            reset_tenant_context(token)


def resume_eligible(
    state: RunState | None, min_idle_seconds: float | None, now: float
) -> bool:
    """Whether the projection says this run may be re-entered right now."""
    if state is None or state.status != STATUS_RUNNING:
        return False
    # A live lease means some worker is executing this run right now,
    # however long its current LLM or tool call has been silent.
    if state.lease_live(now):
        return False
    # No lease information at all: fall back to the silence guard.
    # The sweep is periodic, so without it a lease-less run that was
    # mid-execution would be re-entered and its agent loop run twice.
    # A run yielded by a draining replica is known to be idle: no wait.
    unleased = state.lease_expires_at is None
    if min_idle_seconds is not None and unleased and not state.yielded:
        silence = now - state.last_progress_at
        if silence < min_idle_seconds:
            logger.debug(
                "recovery_skip_active run=%s silence=%.0fs < %.0fs",
                state.run_id,
                silence,
                min_idle_seconds,
            )
            return False
    return True


async def resume_one(
    orchestrator: Any,
    store: CheckpointStore,
    run_id: str,
    state: RunState | None = None,
) -> tuple[str, str | None]:
    """Re-enter one run; ``(outcome, error)`` with outcome resumed/skipped/failed."""
    from baselith.core.db.connection import system_tenant_scope

    # The full document is read only for a run that is really going to resume
    # (the query is what is re-entered), and judged again on that fresh row.
    if state is not None and state.checkpoint is not None:
        # The projection had to load it whole (a store without ``run_states``):
        # it was read a moment ago, as the sweep always did, so do not load twice.
        checkpoint = state.checkpoint
    else:
        with system_tenant_scope():
            checkpoint = await store.load(run_id)
    if (
        checkpoint is None
        or checkpoint.status != STATUS_RUNNING
        or lease_is_live(checkpoint)
    ):
        return "skipped", None
    try:
        # Re-enter under the run's *own* tenant. Without this the
        # resumed run inherited whatever ambient tenant the boot sweep
        # carried, so the orchestrator's tenant-isolation guard either
        # stamped the wrong tenant onto the context or rejected the
        # run outright. Both the ambient contextvar (read by storage /
        # memory / plugin seams) and the explicit context entry are
        # set, because the guard compares the two.
        result = await _process_as_tenant(orchestrator, checkpoint, run_id)
        logger.info("recovery_resumed run=%s", run_id)
        # A queued job's poller and webhook subscribers learn the
        # outcome as if the job itself had finished the run.
        await notify_resumed_completion(checkpoint, result)
        return "resumed", None
    except CheckpointLeaseHeldError:
        # Another worker claimed it between our read and our claim.
        logger.debug("recovery_skip_claimed run=%s", run_id)
        return "skipped", None
    except Exception as exc:
        # One poisoned run must not block the rest of the sweep.
        logger.warning("recovery_failed run=%s error=%s", run_id, exc)
        return "failed", str(exc)
