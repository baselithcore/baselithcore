"""How often recovery may re-enter a run that makes no progress.

A run that takes its process down leaves nothing that says so: its checkpoint
stays ``running``, its lease runs out, and the next sweep resumes it, which takes
down the next process. So the sweep counts before it re-enters.
:func:`claim_for_resume` takes the run's lease and adds one to
``Checkpoint.resume_attempts`` in one atomic store update, before anything of the
run executes, and hands that lease to the attempt (``hand_over_lease``). A
completed step puts the count back to zero. A run already re-entered
``ORCHESTRATOR_RECOVERY_MAX_RESUME_ATTEMPTS`` times since its last step is not
re-entered again: :func:`close_exhausted` fails it.

Only the sweep counts. A resume somebody asked for (a decided approval, an explicit
resume call, a request sent again under its ``Idempotency-Key``, the retry of a
queued job, which the queue bounds itself) claims the run with the plain ``claim``
and leaves the count where it is. A run handed back by a draining replica is
counted like any other: a run that blocks its process until it is told to stop
looks the same.

Counting needs two optional store methods, ``claim_resume`` and ``cancel_resume``.
The three shipped stores have them; the runs of a store without them are resumed
with no limit.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from prometheus_client import Counter

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.checkpoint import STATUS_FAILED, STATUS_RUNNING
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.checkpoint_lease import (
    configured_lease_seconds,
    hand_over_lease,
    new_owner_id,
)
from baselith.core.orchestration.checkpoint_projection import RunState
from baselith.core.orchestration.run_completion import notify_given_up
from baselith.core.orchestration.run_events import EventType, publish_run_event

logger = get_logger(__name__)

__all__ = [
    "REASON_EXHAUSTED",
    "ResumeClaim",
    "claim_for_resume",
    "close_exhausted",
    "configured_max_resume_attempts",
    "was_cut_short",
]

#: What a closed run's ``error`` starts with, and its terminal event's ``error``.
REASON_EXHAUSTED = "resume_attempts_exhausted"

#: Fallback limit when the orchestration settings cannot be read.
DEFAULT_MAX_RESUME_ATTEMPTS = 3

RESUME_EXHAUSTED_TOTAL = Counter(
    "mas_recovery_resume_exhausted_total",
    "Runs crash recovery closed as failed: re-entered as often as allowed "
    "without completing a step.",
)


def configured_max_resume_attempts() -> int:
    """``ORCHESTRATOR_RECOVERY_MAX_RESUME_ATTEMPTS``, or the default on error."""
    try:
        from baselith.core.config.orchestration import get_orchestration_config

        return int(get_orchestration_config().recovery_max_resume_attempts)
    except Exception:  # pragma: no cover - config must not break recovery
        logger.debug("recovery_max_resume_attempts_unavailable", exc_info=True)
        return DEFAULT_MAX_RESUME_ATTEMPTS


def was_cut_short(state: RunState | None, max_attempts: int) -> bool:
    """Whether an earlier resume of this run ended with nothing to show for it.

    Such a run may be what takes the process down, so the sweep re-enters it
    alone. One that is out of attempts is only closed, which is safe beside others.
    """
    return state is not None and 0 < state.resume_attempts < max_attempts


class ResumeClaim:
    """The sweep's hold on one run, from its claim to the end of the attempt.

    ``owner`` is ``None`` when nothing was claimed (the limit is off, or the
    store cannot count): every method is then a no-op and the attempt claims the
    run itself.
    """

    def __init__(self, store: Any, checkpoint: Any, owner: str | None = None) -> None:
        self.store = store
        self.checkpoint = checkpoint
        self.owner = owner

    @asynccontextmanager
    async def attempt(self) -> AsyncIterator[None]:
        """Re-enter the run in this block: it adopts the lease, then it is released."""
        if self.owner is None:
            yield
            return
        try:
            with hand_over_lease(self.checkpoint.run_id, self.owner):
                yield
        finally:
            await asyncio.shield(self.release())

    async def release(self) -> None:
        """Hand the run back; the count stays."""
        await self._give_back("release_lease")

    async def cancel(self) -> None:
        """The run was not re-entered after all: take the count back too."""
        await self._give_back("cancel_resume")

    async def _give_back(self, method: str) -> None:
        """Owner-conditional: a no-op once the lease is no longer ours."""
        from baselith.core.db.connection import system_tenant_scope

        if self.owner is None:
            return
        run_id = self.checkpoint.run_id
        try:
            with system_tenant_scope():
                await getattr(self.store, method)(run_id, self.owner)
        except Exception as exc:
            # The lease runs out on its own; the count stays one too high.
            logger.warning("recovery_%s_failed run=%s error=%s", method, run_id, exc)


async def claim_for_resume(
    store: Any, checkpoint: Any, max_attempts: int
) -> ResumeClaim | None:
    """Claim an interrupted run and count the resumption; ``None`` when it moved.

    Raises:
        CheckpointLeaseHeldError: Another executor claimed it first.
    """
    from baselith.core.db.connection import system_tenant_scope

    counts = all(
        callable(getattr(store, name, None))
        for name in ("claim_resume", "cancel_resume")
    )
    if max_attempts <= 0 or not counts:
        return ResumeClaim(store, checkpoint)
    owner = new_owner_id()
    with system_tenant_scope():
        claimed = await store.claim_resume(
            checkpoint.run_id, owner, configured_lease_seconds()
        )
    if claimed is None:
        return None
    claim = ResumeClaim(store, claimed, owner)
    if claimed.status != STATUS_RUNNING:
        # It ended, or paused for a person, after the sweep read it.
        await claim.cancel()
        return None
    return claim


async def close_exhausted(claim: ResumeClaim, max_attempts: int) -> str | None:
    """Fail a run claimed once more than allowed; its error, or ``None`` if it moved.

    Whoever follows the run learns it here: the terminal run event, the
    originator of a queued job, one metric and one log line.
    """
    from baselith.core.db.connection import system_tenant_scope

    checkpoint = claim.checkpoint
    checkpoint.resume_attempts -= 1  # this claim re-enters nothing
    attempts = checkpoint.resume_attempts
    checkpoint.status = STATUS_FAILED
    checkpoint.error = (
        f"{REASON_EXHAUSTED}: resumed {attempts} times without completing a step "
        f"(limit {max_attempts})"
    )
    undo = claim.cancel
    try:
        with system_tenant_scope():
            await claim.store.save(checkpoint)
        undo = claim.release
    except CheckpointConflictError:
        return None
    finally:
        await undo()
    RESUME_EXHAUSTED_TOTAL.inc()
    logger.warning(
        "recovery_run_given_up run=%s resume_attempts=%d limit=%d",
        checkpoint.run_id,
        attempts,
        max_attempts,
    )
    publish_run_event(
        checkpoint.run_id,
        EventType.ERROR,
        {"error": REASON_EXHAUSTED, "resume_attempts": attempts},
    )
    await notify_given_up(checkpoint)
    return str(checkpoint.error)
