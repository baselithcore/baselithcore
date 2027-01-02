"""Re-entering one interrupted run: the eligibility test and the resume itself.

Split out of :mod:`baselith.core.orchestration.recovery` for the module size cap.

Three rules keep a resumed run from coming back forever:

* **A catalog workflow run is not a chat query.** Its checkpoint (intent
  ``workflow:<id>``, the JSON input as ``query``) is handed to the workflow
  runtime's own resume path, never to ``orchestrator.process``. When no
  workflow runtime runs in this process (``WORKFLOWS_ENABLED`` off) the run is
  failed with that reason; while the runtime is enabled but not started yet it
  is left for the next sweep.
* **A failed resume must end the run.** When the re-entered run comes back as
  an error but its checkpoint is still ``running`` with no live lease (no
  handler for its intent, the input guard refused its query), the checkpoint
  is failed with that error, instead of staying ``running`` and being
  re-entered by every later sweep. A workflow run whose resume left its
  checkpoint ``running`` (the workflow no longer checkpoints) is failed the
  same way.
* **A run that never advances is given up.** A run that takes its process down
  returns nothing to judge, so each re-entry is counted beforehand, and past the
  limit the run is failed
  (:mod:`~baselith.core.orchestration.recovery_attempts`).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.checkpoint import (
    STATUS_FAILED,
    STATUS_RUNNING,
    CheckpointStore,
)
from baselith.core.orchestration.checkpoint_errors import (
    CheckpointConflictError,
    CheckpointLeaseHeldError,
)
from baselith.core.orchestration.checkpoint_lease import lease_is_live, was_yielded
from baselith.core.orchestration.checkpoint_projection import (
    RunState,
    started_by_orchestrator,
)
from baselith.core.orchestration.recovery_attempts import (
    ResumeClaim,
    claim_for_resume,
    close_exhausted,
)
from baselith.core.orchestration.run_completion import notify_resumed_completion

logger = get_logger(__name__)

__all__ = ["resume_eligible", "resume_one"]


#: Longest reason copied from a run's own answer onto its failed checkpoint.
_MAX_REASON_CHARS = 300


@contextmanager
def _as_tenant(checkpoint: Any) -> Iterator[str | None]:
    """Bind the run's tenant for the block; yields it (``None`` when unscoped).

    The ambient tenant contextvar is set for the duration of the resume (so
    tenant-scoped storage, memory and plugin seams see the right owner) and
    restored afterwards, success or failure — a sweep resumes many runs and
    must not leak one run's tenant into the next.
    """
    from baselith.core.context import reset_tenant_context, set_tenant_context

    tenant_id = getattr(checkpoint, "tenant_id", None)
    token = set_tenant_context(tenant_id) if tenant_id else None
    try:
        yield tenant_id
    finally:
        if token is not None:
            reset_tenant_context(token)


async def _process_as_tenant(orchestrator: Any, checkpoint: Any, run_id: str) -> Any:
    """Re-enter ``process(..., resume=True)`` bound to the run's tenant."""
    with _as_tenant(checkpoint) as tenant_id:
        context: dict[str, Any] = {"tenant_id": tenant_id} if tenant_id else {}
        return await orchestrator.process(
            checkpoint.query or "",
            context=context,
            run_id=run_id,
            resume=True,
        )


async def _fail_if_unfinished(
    store: CheckpointStore, run_id: str, reason: str
) -> str | None:
    """Fail a run its resume left ``running``; the recorded error, or ``None``.

    Judged on the fresh row: a run that finished, paused, is owned by a live
    lease, or was handed back by a draining replica is left alone.
    """
    from baselith.core.db.connection import system_tenant_scope

    with system_tenant_scope():
        fresh = await store.load(run_id)
        if (
            fresh is None
            or fresh.status != STATUS_RUNNING
            or lease_is_live(fresh)
            or was_yielded(fresh)
        ):
            return None
        fresh.status = STATUS_FAILED
        fresh.error = f"resume_unfinished: {reason[:_MAX_REASON_CHARS]}"
        try:
            await store.save(fresh)
        except CheckpointConflictError:
            return None  # it moved after we read it: someone else has it
    logger.warning("recovery_run_failed_unfinished run=%s reason=%s", run_id, reason)
    return fresh.error


def _error_reason(result: Any) -> str | None:
    """The error a resumed run returned (``None`` for an answer)."""
    if isinstance(result, dict) and result.get("error"):
        return str(result.get("response") or "the resumed run returned an error")
    return None


def _workflow_intent_prefix() -> str:
    from baselith.core.workflows.runtime import INTENT_PREFIX

    return INTENT_PREFIX


def _workflow_service() -> Any | None:
    from baselith.core.workflows.service import get_workflow_service

    return get_workflow_service()


async def _without_workflow_service(
    store: CheckpointStore, run_id: str
) -> tuple[str, str | None]:
    """The outcome of a workflow run in a process that runs no workflows."""
    from baselith.core.config.workflows import get_workflows_config

    if get_workflows_config().enabled:
        # Enabled but not started yet (boot order): the next sweep has it.
        return "skipped", None
    error = await _fail_if_unfinished(
        store,
        run_id,
        "a workflow run cannot resume: WORKFLOWS_ENABLED is off in this process",
    )
    return ("failed", error) if error else ("skipped", None)


async def _resume_workflow_run(
    service: Any, store: CheckpointStore, claim: ResumeClaim, run_id: str
) -> tuple[str, str | None]:
    """Hand a catalog workflow run to the workflow runtime's resume path."""
    from baselith.core.workflows.runtime import (
        RuntimeBusyError,
        UnknownRunError,
        UnknownWorkflowError,
    )

    try:
        async with claim.attempt():
            try:
                with _as_tenant(claim.checkpoint):
                    record = await service.runtime.resume(run_id)
            except (RuntimeBusyError, UnknownRunError):
                await claim.cancel()  # refused at the door: nothing was re-entered
                raise
    except (CheckpointLeaseHeldError, RuntimeBusyError, UnknownRunError):
        # Claimed elsewhere, no free run slot, or gone: the next sweep decides.
        return "skipped", None
    except UnknownWorkflowError as exc:
        error = await _fail_if_unfinished(
            store, run_id, f"workflow {exc} is no longer in the catalog"
        )
        return "failed", error or f"workflow {exc} is no longer in the catalog"
    except Exception as exc:
        logger.warning("recovery_failed run=%s error=%s", run_id, exc)
        return "failed", str(exc)
    error = await _fail_if_unfinished(
        store,
        run_id,
        f"the workflow run ended {record.status} without updating its checkpoint",
    )
    if error:
        return "failed", error
    logger.info("recovery_resumed_workflow run=%s status=%s", run_id, record.status)
    return "resumed", None


def resume_eligible(
    state: RunState | None, min_idle_seconds: float | None, now: float
) -> bool:
    """Whether the projection says this run may be re-entered right now."""
    if state is None or state.status != STATUS_RUNNING:
        return False
    # Somebody else's work, kept in the same store: whoever started it goes on.
    if not state.orchestrated:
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
    *,
    max_attempts: int = 0,
) -> tuple[str, str | None]:
    """Re-enter one run; ``(outcome, error)`` with outcome resumed/skipped/failed.

    With ``max_attempts``, a run already re-entered that often since its last
    completed step is failed instead (``0``: no limit, nothing is counted).
    """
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
        or not started_by_orchestrator(checkpoint)
    ):
        return "skipped", None
    is_workflow = (checkpoint.intent or "").startswith(_workflow_intent_prefix())
    service = _workflow_service() if is_workflow else None
    if is_workflow and service is None:
        return await _without_workflow_service(store, run_id)
    try:
        claim = await claim_for_resume(store, checkpoint, max_attempts)
        if claim is None:
            return "skipped", None
        if claim.owner is not None and claim.checkpoint.resume_attempts > max_attempts:
            error = await close_exhausted(claim, max_attempts)
            return ("failed", error) if error else ("skipped", None)
        if is_workflow:
            return await _resume_workflow_run(service, store, claim, run_id)
        # Re-enter under the run's *own* tenant. Without this the
        # resumed run inherited whatever ambient tenant the boot sweep
        # carried, so the orchestrator's tenant-isolation guard either
        # stamped the wrong tenant onto the context or rejected the
        # run outright. Both the ambient contextvar (read by storage /
        # memory / plugin seams) and the explicit context entry are
        # set, because the guard compares the two.
        async with claim.attempt():
            result = await _process_as_tenant(orchestrator, checkpoint, run_id)
        # An error result normally ended the run already. The input guard
        # refuses a query before the run is opened: end it here rather than let
        # every later sweep re-enter it.
        error = _error_reason(result)
        if error is None:
            logger.info("recovery_resumed run=%s", run_id)
        else:
            await _fail_if_unfinished(store, run_id, error)
        # A queued job's poller and webhook subscribers learn the
        # outcome as if the job itself had finished the run.
        await notify_resumed_completion(checkpoint, result)
        return ("failed", error) if error else ("resumed", None)
    except CheckpointLeaseHeldError:
        # Another worker claimed it between our read and our claim.
        logger.debug("recovery_skip_claimed run=%s", run_id)
        return "skipped", None
    except Exception as exc:
        # One poisoned run must not block the rest of the sweep.
        logger.warning("recovery_failed run=%s error=%s", run_id, exc)
        return "failed", str(exc)
