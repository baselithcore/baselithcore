"""The stale-run sweep: fail ``running`` runs that stopped making progress.

Split out of :mod:`baselith.core.orchestration.recovery` for the module size cap;
that module re-exports everything here, and remains the import path.
"""

from __future__ import annotations

import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.checkpoint import (
    STATUS_FAILED,
    STATUS_RUNNING,
    CheckpointStore,
)
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.checkpoint_projection import (
    RunState,
    project_run_states,
)
from baselith.core.orchestration.run_completion import notify_given_up

logger = get_logger(__name__)

__all__ = ["StaleSweepReport", "last_progress_at", "sweep_stale_runs"]


@dataclass
class StaleSweepReport:
    """Outcome of one stale-run sweep."""

    stale: list[str] = field(default_factory=list)
    checked: int = 0


def last_progress_at(checkpoint: Any) -> float:
    """When this run last demonstrably moved.

    The newer of ``updated_at`` (bumped on every step save) and the
    per-attempt loop heartbeat ``plugin_data["loop_last_progress_at"]``. Both
    sweeps read the same value: "has this run gone quiet?" must not have two
    answers, or a run could be simultaneously fresh enough to re-enter and
    silent enough to fail.
    """
    heartbeat = 0.0
    plugin_data = getattr(checkpoint, "plugin_data", None) or {}
    raw = plugin_data.get("loop_last_progress_at")
    if isinstance(raw, int | float):
        heartbeat = float(raw)
    return max(float(getattr(checkpoint, "updated_at", 0.0) or 0.0), heartbeat)


async def sweep_stale_runs(
    store: CheckpointStore,
    *,
    max_age_seconds: float,
    tenant_id: str | None = None,
    max_runs: int = 50,
    now: float | None = None,
    run_ids: Sequence[str] | None = None,
    states: Mapping[str, RunState] | None = None,
    exclude: Collection[str] = (),
) -> StaleSweepReport:
    """Fail ``running`` runs that stopped making progress.

    A liveness probe answers HTTP while an agent loop is wedged; the
    checkpoint knows better. A run's last progress is the newer of its
    ``updated_at`` (bumped on every step save) and the per-attempt loop
    heartbeat ``plugin_data["loop_last_progress_at"]``. A ``running`` run
    whose last progress is older than ``max_age_seconds`` is marked
    ``failed`` with an explanatory error, so operators see a wedge instead
    of an eternally "running" ghost. Runs ``awaiting_approval`` are never
    swept — they are waiting on a human, not stuck.

    The decision is made from a **projection** of the page of runs (one
    statement on a store that supports it, see
    :mod:`~baselith.core.orchestration.checkpoint_projection`), and only a run
    that looks stale is loaded whole and judged again on the fresh row before it
    is failed, so a run that moved in between is never failed.

    Whoever is waiting for the run (the client polling a queued job) is told once
    the run is failed, see
    :mod:`~baselith.core.orchestration.run_completion`.

    Args:
        store: The shared checkpoint store.
        max_age_seconds: Progress-silence threshold.
        tenant_id: Optional tenant scope.
        max_runs: Bound per sweep.
        now: Clock override (tests).
        run_ids: The resumable page, when the caller already listed it (the
            recovery cycle lists once for both sweeps); ``None`` lists it.
        states: Their projection, when the caller already read it.
        exclude: Runs to leave out (the ones the resume pass just re-entered).

    Returns:
        StaleSweepReport with the failed run ids and how many were checked.
    """
    from baselith.core.db.connection import system_tenant_scope

    report = StaleSweepReport()
    current = now if now is not None else time.time()
    skip = set(exclude)
    given_up: list[Any] = []
    # Every store call here is maintenance across all tenants: find interrupted
    # runs, read them, mark the wedged ones failed. There is no run to inherit a
    # tenant from, and the write keeps the row's own ``tenant_id`` (the store
    # scopes by column, not by the session GUC), so the sweep declares itself
    # the way the tenant purge does.
    with system_tenant_scope():
        if run_ids is None:
            run_ids = await store.list_resumable(tenant_id)
        window = [run_id for run_id in run_ids[:max_runs] if run_id not in skip]
        known = dict(states or {})
        missing = [run_id for run_id in window if run_id not in known]
        if missing:
            known.update(await project_run_states(store, missing))
        for run_id in window:
            state = known.get(run_id)
            if state is None or state.status != STATUS_RUNNING:
                continue
            report.checked += 1
            if current - state.last_progress_at <= max_age_seconds:
                continue
            # A run that looks stale is judged again on its whole, fresh row. A
            # copy the projection loaded is older than the resume pass, which
            # claims what it tries to re-enter and so moves its version.
            checkpoint = await store.load(run_id)
            if checkpoint is None or checkpoint.status != STATUS_RUNNING:
                continue
            silence = current - last_progress_at(checkpoint)
            if silence <= max_age_seconds:
                continue
            checkpoint.status = STATUS_FAILED
            checkpoint.error = (
                f"stale: no progress for {silence:.0f}s "
                f"(threshold {max_age_seconds:.0f}s)"
            )
            try:
                await store.save(checkpoint)
            except CheckpointConflictError:
                # The run moved after we read it: not stale after all.
                logger.debug("stale_sweep_skip_moved run=%s", run_id)
                continue
            report.stale.append(run_id)
            given_up.append(checkpoint)
            logger.warning("stale_run_failed run=%s silence=%.0fs", run_id, silence)
    # Outside the system scope: each notifier runs as the tenant of its run.
    for checkpoint in given_up:
        await notify_given_up(checkpoint)
    return report
