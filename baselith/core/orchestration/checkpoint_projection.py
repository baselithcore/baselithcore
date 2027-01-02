"""A run's liveness, without its document.

The recovery sweeps ask the same three questions of every run they list: is it
still ``running``, does a live lease cover it, and when did it last move. None of
that needs the checkpoint document (the query, every tool result, the answer),
yet each sweep used to ``load`` the whole thing, one run at a time, to read a
status and two timestamps.

:class:`RunState` is just those facts. A store that can answer for a page of runs
in one statement says so by implementing the optional
``run_states(run_ids)`` method (the Postgres store does, in one ``run_id =
ANY(...)`` query that reads the document once per row and returns only the
fields below); for any other store :func:`project_run_states` falls back to
loading each run, which is exactly what the sweeps did before.

Both sweeps reach the same answer from the same projection, so "has this run gone
quiet?" cannot have two answers within one cycle.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.checkpoint_lease import YIELDED_KEY, lease_is_live

logger = get_logger(__name__)

__all__ = [
    "RunState",
    "load_checkpoints",
    "project_run_states",
    "started_by_orchestrator",
    "state_from_checkpoint",
    "state_from_row",
]

_PROGRESS_KEY = "loop_last_progress_at"


@dataclass(frozen=True, slots=True)
class RunState:
    """What a recovery sweep needs to know about one run.

    Attributes:
        run_id: The run.
        status: Its checkpoint status.
        tenant_id: Its tenant, if recorded.
        owner: The lease owner, ``None`` when unowned.
        lease_expires_at: The lease expiry on the local clock, ``None`` when the
            run carries no lease at all (a store without lease support, or a row
            written before leases existed).
        updated_at: When the last step was saved (the document's own stamp).
        loop_progress_at: The per-attempt loop heartbeat, ``0.0`` when absent.
        yielded: Whether a draining replica handed the run back
            (:data:`~baselith.core.orchestration.checkpoint_lease.YIELDED_KEY`).
        checkpoint: The whole checkpoint, only when the projection had to load it
            (a store without ``run_states``); the sweeps then reuse it instead of
            loading the run a second time. ``None`` from a store that projects.
        resume_attempts: Times recovery re-entered it since its last step.
        orchestrated: See :func:`started_by_orchestrator`.
    """

    run_id: str
    status: str
    tenant_id: str | None
    owner: str | None
    lease_expires_at: float | None
    updated_at: float
    loop_progress_at: float
    yielded: bool
    checkpoint: Any = field(default=None, compare=False, repr=False)
    resume_attempts: int = 0
    orchestrated: bool = True

    @property
    def last_progress_at(self) -> float:
        """The newer of ``updated_at`` and the loop heartbeat."""
        return max(self.updated_at, self.loop_progress_at)

    def lease_live(self, now: float | None = None) -> bool:
        """Whether an owner holds a lease that has not expired."""
        return lease_is_live(self, now)


def _number(value: Any) -> float:
    return (
        float(value)
        if isinstance(value, int | float) and not isinstance(value, bool)
        else 0.0
    )


def started_by_orchestrator(checkpoint: Any) -> bool:
    """Whether the orchestrator started this run, and so can take it up again.

    Code that keeps its own work in the checkpoint store (a pipeline, a request
    for a decision) writes a checkpoint with neither an intent nor inputs, and goes
    on by itself. Its ``query`` is a label, not a question: re-entered here it would
    be classified, answered as a chat message and closed with that answer. The
    orchestrator records the inputs when the run opens and the intent once it is
    known, so one of its own has at least one of them.
    """
    return bool(
        getattr(checkpoint, "intent", None) or getattr(checkpoint, "inputs", None)
    )


def state_from_checkpoint(checkpoint: Any) -> RunState:
    """Project a loaded checkpoint (the fallback for stores without ``run_states``)."""
    plugin_data = getattr(checkpoint, "plugin_data", None) or {}
    expires = getattr(checkpoint, "lease_expires_at", None)
    return RunState(
        run_id=checkpoint.run_id,
        status=checkpoint.status,
        tenant_id=getattr(checkpoint, "tenant_id", None),
        owner=getattr(checkpoint, "owner", None),
        lease_expires_at=None if expires is None else float(expires),
        updated_at=_number(getattr(checkpoint, "updated_at", 0.0)),
        loop_progress_at=_number(plugin_data.get(_PROGRESS_KEY)),
        yielded=bool(plugin_data.get(YIELDED_KEY)),
        resume_attempts=int(getattr(checkpoint, "resume_attempts", 0) or 0),
        orchestrated=started_by_orchestrator(checkpoint),
        checkpoint=checkpoint,
    )


def state_from_row(row: Mapping[str, Any], *, now: float | None = None) -> RunState:
    """Build a :class:`RunState` from a Postgres projection row.

    The lease arrives as ``lease_remaining`` (seconds left by the *database*
    clock, negative once expired, ``NULL`` when unleased), converted here to a
    local-clock expiry exactly as the store's ``load`` does, so a skewed replica
    clock cannot make a live lease look expired.
    """
    current = time.time() if now is None else now
    remaining = row.get("lease_remaining")
    return RunState(
        run_id=str(row["run_id"]),
        status=str(row["status"]),
        tenant_id=row.get("tenant_id"),
        owner=row.get("owner"),
        lease_expires_at=None if remaining is None else current + float(remaining),
        updated_at=_number(row.get("doc_updated_at")),
        loop_progress_at=_number(row.get("loop_progress")),
        yielded=bool(row.get("yielded")),
        resume_attempts=int(row.get("resume_attempts") or 0),
        orchestrated=bool(row.get("orchestrated", True)),
    )


async def project_run_states(store: Any, run_ids: Sequence[str]) -> dict[str, RunState]:
    """The :class:`RunState` of each run that still exists.

    One round trip when the store implements ``run_states``; otherwise one
    ``load`` per run. A run that is gone (deleted since it was listed) is absent
    from the result, which callers treat as "skip".
    """
    if not run_ids:
        return {}
    bulk = getattr(store, "run_states", None)
    if callable(bulk):
        return dict(await bulk(list(run_ids)))
    states: dict[str, RunState] = {}
    for run_id in run_ids:
        checkpoint = await store.load(run_id)
        if checkpoint is not None:
            states[run_id] = state_from_checkpoint(checkpoint)
    return states


async def load_checkpoints(store: Any, run_ids: Sequence[str]) -> dict[str, Any]:
    """The checkpoints of ``run_ids`` that exist and could be read, by run id.

    One ``run_id = ANY(...)`` statement when the store implements ``load_many``;
    otherwise the loads run concurrently, as the callers did before. This is a
    *listing* helper: a run that cannot be read (a corrupt row, a failed load) is
    left out, debug-logged, rather than failing the whole listing.
    """
    if not run_ids:
        return {}
    bulk = getattr(store, "load_many", None)
    try:
        if callable(bulk):
            return dict(await bulk(list(run_ids)))
        results = await asyncio.gather(
            *(store.load(run_id) for run_id in run_ids), return_exceptions=True
        )
    except Exception:  # silent-ok: an unreadable batch must not hide the others
        logger.debug("checkpoint_batch_unreadable", exc_info=True)
        return {}
    loaded: dict[str, Any] = {}
    for run_id, result in zip(run_ids, results, strict=True):
        if isinstance(result, BaseException) or result is None:
            continue
        loaded[run_id] = result
    return loaded
