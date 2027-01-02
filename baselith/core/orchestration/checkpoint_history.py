"""State history and time-travel over versioned checkpoint snapshots.

The base checkpoint flow (:mod:`baselith.core.orchestration.checkpoint`) keeps exactly
one live row per run — enough to resume after a crash, but the past is
overwritten on every save. When history is enabled
(``ORCHESTRATOR_CHECKPOINT_HISTORY_ENABLED``), stores additionally append an
immutable snapshot of the checkpoint at every version, and this module turns
those snapshots into LangGraph-style time-travel primitives:

* :func:`list_runs` — recent run summaries in any state (the operator read
  path; :meth:`CheckpointStore.list_resumable` only answers crash recovery).
* :func:`get_state_history` — version-ascending summaries of a run's states.
* :func:`get_state` — the full checkpoint exactly as it was at a version.
* :func:`fork_run` — copy the state at a version into a **new** run: the fork
  carries the source's recorded steps up to that point, so resuming it replays
  those steps (no side effects re-executed) and continues live from the fork
  point. Rewind = fork at an earlier version. A fork is born ``not_started``:
  nothing executes, crash recovery included, until it is resumed by its id.

History support is duck-typed like the ``save_step`` fast-path: stores expose
optional ``list_snapshots`` / ``load_snapshot`` methods; against a store
without them these helpers degrade to "no history" (empty list / ``None``)
instead of failing, so protocol-only stores keep working.
"""

from __future__ import annotations

import uuid
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.checkpoint import (
    STATUS_NOT_STARTED,
    Checkpoint,
    CheckpointStore,
)

logger = get_logger(__name__)


async def list_runs(
    store: CheckpointStore,
    *,
    tenant_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
    before: tuple[float, str] | None = None,
) -> list[dict[str, Any]]:
    """Recent run summaries, newest first, in **any** state.

    ``before`` is the ``(updated_at, run_id)`` of the last row of the previous
    page. Only passed on when given: an older store may not take it.

    Duck-typed like the history helpers: a store without ``list_runs`` degrades
    to its resumable ids loaded individually, so protocol-only stores still
    return something useful instead of failing.
    """
    lister = getattr(store, "list_runs", None)
    if lister is not None:
        keyset = {} if before is None else {"before": before}
        rows: list[dict[str, Any]] = await lister(
            tenant_id=tenant_id, status=status, limit=limit, **keyset
        )
        return rows

    from baselith.core.orchestration.checkpoint_memory import summarize_run

    out: list[dict[str, Any]] = []
    for run_id in await store.list_resumable(tenant_id):
        checkpoint = await store.load(run_id)
        if checkpoint is None:
            continue
        if status is not None and checkpoint.status != status:
            continue
        out.append(summarize_run(checkpoint.to_dict()))
    out.sort(key=lambda r: (r["updated_at"], r["run_id"]), reverse=True)
    if before is not None:
        out = [r for r in out if (r["updated_at"], r["run_id"]) < before]
    return out[: max(0, limit)] if limit else out


async def get_state_history(
    store: CheckpointStore, run_id: str
) -> list[dict[str, Any]]:
    """Version-ascending snapshot summaries for a run.

    Each summary is ``{version, status, step, updated_at}``. Returns an empty
    list when the store records no history (disabled, or a store without
    snapshot support).
    """
    list_snapshots = getattr(store, "list_snapshots", None)
    if list_snapshots is None:
        return []
    snapshots: list[dict[str, Any]] = await list_snapshots(run_id)
    return snapshots


async def get_state(
    store: CheckpointStore, run_id: str, version: int
) -> Checkpoint | None:
    """The full checkpoint state as recorded at ``version``, or ``None``."""
    load_snapshot = getattr(store, "load_snapshot", None)
    if load_snapshot is None:
        return None
    snapshot: Checkpoint | None = await load_snapshot(run_id, version)
    return snapshot


async def fork_run(
    store: CheckpointStore,
    run_id: str,
    version: int,
    new_run_id: str | None = None,
) -> Checkpoint | None:
    """Fork a run from its state at ``version`` into a fresh run, not started.

    The fork keeps the source's query/intent/budget/inputs and — crucially — the
    ``steps`` idempotency map recorded up to the snapshot, so
    ``process(run_id=<fork>, resume=True)`` replays those steps without
    re-executing side effects and diverges live after the fork point.
    Terminal fields (``answer``/``error``/``pending_approval``) are cleared
    and the version counter restarts at 0 for the new run.

    The fork is only written, never executed: its status is ``not_started``, which
    the recovery sweep does not pick up. A fork made to inspect a failure would
    otherwise repeat, unasked, the effects that follow the fork point.

    Returns:
        The persisted fork checkpoint, or ``None`` when the source run or
        version has no recorded snapshot.
    """
    snapshot = await get_state(store, run_id, version)
    if snapshot is None:
        return None
    fork = Checkpoint(
        run_id=new_run_id or uuid.uuid4().hex,
        tenant_id=snapshot.tenant_id,
        query=snapshot.query,
        intent=snapshot.intent,
        status=STATUS_NOT_STARTED,
        step=snapshot.step,
        budget=snapshot.budget,
        trajectory=snapshot.trajectory,
        plugin_data=snapshot.plugin_data,
        steps=snapshot.steps,
        inputs=snapshot.inputs,
        # What the run met before the fork point belongs to the fork too.
        notes=snapshot.notes,
        forked_from={"run_id": run_id, "version": version},
    )
    await store.save(fork)
    logger.info(
        "checkpoint_fork source=%s version=%d fork=%s steps=%d",
        run_id,
        version,
        fork.run_id,
        len(fork.steps),
    )
    return fork


__all__ = ["fork_run", "get_state", "get_state_history", "list_runs"]
