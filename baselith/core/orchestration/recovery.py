"""
Crash recovery for checkpointed runs.

``CheckpointStore.list_resumable`` surfaces runs that survived a process
crash (`running`) or are paused for review (`awaiting_approval`). This module
is the consumer that closes the always-on loop: at startup (or on demand) it
re-enters interrupted `running` runs via ``process(run_id=..., resume=True)``
— completed tool steps replay from the store, so recovery is idempotent.

Runs paused ``awaiting_approval`` are intentionally left alone: they are
waiting for a human decision (the /approvals API), not for a restart. So are
forks nobody has resumed (``not_started``): they were never interrupted.

Ownership is decided by the per-run lease
(:mod:`baselith.core.orchestration.checkpoint_lease`), not guessed from
silence: a run is only re-entered once its lease has expired, and the resume
itself claims the lease atomically before anything executes, so two sweeps
racing for the same run resolve to one executor. Silence is only consulted for
a run that carries no lease at all (a store without lease support, or a row
written before the upgrade).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.checkpoint import (
    CheckpointStore,
)
from baselith.core.orchestration.checkpoint_projection import (
    RunState,
    project_run_states,
)
from baselith.core.orchestration.recovery_attempts import (
    configured_max_resume_attempts,
    was_cut_short,
)
from baselith.core.orchestration.recovery_resume import resume_eligible, resume_one
from baselith.core.orchestration.recovery_stale import (
    StaleSweepReport,
    last_progress_at,
    sweep_stale_runs,
)

logger = get_logger(__name__)

#: Runs one sweep re-enters at the same time. Each resume is a whole agent loop
#: (LLM and tool calls), so the bound is small: it exists to drain a backlog in
#: a fraction of the time, not to turn recovery into a load spike.
DEFAULT_RESUME_CONCURRENCY = 4

#: How many listed runs one cycle projects (one statement). The sweeps used to
#: load up to 50 and 20 runs one by one; a window this size costs the server about
#: the same and a single round trip, and it lets the resume pass pick its runs
#: from further than the head of the list (a few long-silent leased runs at the
#: front no longer hide everything behind them).
INSPECT_WINDOW = 100

#: Cycles in a row the loop runs without sleeping while a backlog remains, so a
#: backlog drains at the speed of the resumes, not one batch per interval, yet a
#: pathological one cannot monopolise the replica for ever.
MAX_BURST_CYCLES = 20


@dataclass
class RecoveryReport:
    """Outcome of one recovery sweep.

    Attributes:
        resumed: Runs re-entered and finished by this sweep.
        failed: ``run_id`` to error, for resumes that raised or ended without an
            outcome, and for runs closed for lack of progress.
        skipped: Runs listed but left alone (not ``running``, live lease, claimed
            by another worker, still within the silence guard, or gone).
        backlog: Runs that were eligible but beyond ``max_runs``, plus runs listed
            beyond the inspected window: a lower bound on what the next sweep has
            to do. ``0`` means this sweep saw everything.
    """

    resumed: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)
    backlog: int = 0


async def resume_interrupted_runs(
    orchestrator: Any,
    store: CheckpointStore,
    *,
    tenant_id: str | None = None,
    max_runs: int = 20,
    lock: Any | None = None,
    min_idle_seconds: float | None = None,
    concurrency: int = DEFAULT_RESUME_CONCURRENCY,
    run_ids: Sequence[str] | None = None,
    states: Mapping[str, RunState] | None = None,
    max_resume_attempts: int | None = None,
) -> RecoveryReport:
    """Resume runs left in the ``running`` state by a crash/restart.

    Args:
        orchestrator: Object exposing ``process(query, run_id=..., resume=True)``
            and wired with the same ``store``.
        store: The shared checkpoint store.
        tenant_id: Optional tenant scope.
        max_runs: Upper bound per sweep — a backlog of interrupted runs is
            drained across sweeps rather than hammering providers at boot.
        lock: Optional cross-replica mutex (``DistributedLock``-compatible:
            ``acquire(blocking=False)``/``release()``). With ``WEB_CONCURRENCY
            > 1`` or multiple replicas every worker runs this sweep at boot;
            the lock makes exactly one of them do the work — a worker that
            loses the non-blocking race skips the sweep entirely. Acquisition
            errors fail OPEN (the sweep still runs): recovery matters more
            than exclusion, and the worst case is today's duplicate sweep.
        min_idle_seconds: For a run that carries **no lease**, skip it while
            its last progress is newer than this. ``None`` (the default)
            applies no silence guard. A leased run ignores it: a live lease
            means skip, an expired one means resume.
        concurrency: Runs re-entered at the same time (at least 1). The claim on
            each run's lease is still atomic, so concurrency never lets two
            executors share a run. Runs an earlier resume of which was cut short
            are re-entered after the others and one at a time: if one of them is
            what takes the process down, it takes no other run with it.
        run_ids: The resumable page, when the caller already listed it (the
            recovery cycle lists once for both sweeps); ``None`` lists it.
        states: Their projection, when the caller already read it.
        max_resume_attempts: Times a run is re-entered without completing a step
            before it is failed (:mod:`~baselith.core.orchestration.recovery_attempts`);
            ``0`` turns the limit off, ``None`` reads
            ``recovery_max_resume_attempts`` from the orchestration settings.

    Returns:
        RecoveryReport listing resumed, failed (run_id → error) and skipped
        (non-``running``, e.g. awaiting approval) runs, and the backlog left.

    Note:
        Two bounds compose here. ``list_resumable`` returns at most one page
        (``DEFAULT_RESUMABLE_LIMIT``), so a crash that left tens of thousands of
        runs behind never materializes the whole backlog at startup; the sweep
        reads the liveness of the first :data:`INSPECT_WINDOW` of that page in
        one statement and re-enters at most ``max_runs`` of the runs that may be
        re-entered. The remainder is picked up by later sweeps — resumed runs
        leave the resumable set as they complete, so the page advances. The call
        is deliberately made without an explicit ``limit`` so third-party stores
        predating the parameter keep working.
    """
    from baselith.core.db.connection import system_tenant_scope

    limit = (
        configured_max_resume_attempts()
        if max_resume_attempts is None
        else max_resume_attempts
    )
    report = RecoveryReport()
    held = False
    if lock is not None:
        try:
            held = bool(await lock.acquire(blocking=False))
        except Exception as exc:
            logger.warning(
                "recovery_lock_unavailable error=%s (sweeping without "
                "cross-replica exclusion)",
                exc,
            )
            held = False
            lock = None
        else:
            if not held:
                logger.info("recovery_sweep_skipped: another replica holds the lock")
                return report
    try:
        # Discovery and inspection are cross-tenant by construction — the sweep
        # is looking for *whose* runs were interrupted, so it cannot borrow the
        # identity of a run it has not found yet. It is also started at boot and
        # loops forever (``baselith.core.api._recovery_startup``), so under
        # ``DB_RLS_ENABLED`` the unbound checkout raised ``TenantContextError``
        # straight into the cycle's own fail-open handler: a
        # ``recovery_cycle_failed`` warning every interval and crash recovery
        # that silently never ran. Only the reads are scoped; the resume below
        # still rebinds to the run's own tenant.
        with system_tenant_scope():
            if run_ids is None:
                run_ids = await store.list_resumable(tenant_id)
            window = list(run_ids[:INSPECT_WINDOW])
            known = dict(states or {})
            missing = [run_id for run_id in window if run_id not in known]
            if missing:
                known.update(await project_run_states(store, missing))
        now = time.time()
        eligible: list[str] = []
        for run_id in window:
            if resume_eligible(known.get(run_id), min_idle_seconds, now):
                eligible.append(run_id)
            else:
                report.skipped.append(run_id)
        chosen = eligible[:max_runs]
        alone = [r for r in chosen if was_cut_short(known.get(r), limit)]
        together = [r for r in chosen if r not in alone]
        gate = asyncio.Semaphore(max(1, concurrency))

        async def _guarded(run_id: str) -> tuple[str, str | None]:
            async with gate:
                return await resume_one(
                    orchestrator,
                    store,
                    run_id,
                    known.get(run_id),
                    max_attempts=limit,
                )

        results = await asyncio.gather(*(_guarded(run_id) for run_id in together))
        outcomes = dict(zip(together, results, strict=True))
        for run_id in sorted(alone, key=lambda r: known[r].resume_attempts):
            outcomes[run_id] = await _guarded(run_id)
        for run_id in chosen:
            outcome, error = outcomes[run_id]
            if outcome == "resumed":
                report.resumed.append(run_id)
            elif outcome == "failed":
                report.failed[run_id] = error or ""
            else:
                report.skipped.append(run_id)
        report.backlog = (len(eligible) - len(chosen)) + (len(run_ids) - len(window))
        if report.backlog:
            # ``run_ids`` is one bounded page, so this is a lower bound on the
            # real backlog, not a total.
            logger.info(
                "recovery_backlog remaining_at_least=%d (max_runs=%d per sweep)",
                report.backlog,
                max_runs,
            )
    finally:
        if lock is not None and held:
            await lock.release()
    return report


def _configured_resume_after_seconds() -> float:
    """``recovery_resume_after_seconds``, or the sweep interval as fallback."""
    try:
        from baselith.core.config.orchestration import get_orchestration_config

        return float(get_orchestration_config().recovery_resume_after_seconds)
    except Exception:  # pragma: no cover - config must not break recovery
        logger.debug("recovery_resume_after_unavailable", exc_info=True)
        return 300.0


async def _list_and_project(
    store: CheckpointStore, tenant_id: str | None
) -> tuple[list[str] | None, dict[str, RunState] | None]:
    """The resumable page and its liveness, read once for both sweeps.

    ``(None, None)`` when the read failed: each sweep then lists for itself and
    fails (or not) on its own, exactly as when they were independent.
    """
    from baselith.core.db.connection import system_tenant_scope

    try:
        with system_tenant_scope():
            run_ids = list(await store.list_resumable(tenant_id))
            states = await project_run_states(store, run_ids[:INSPECT_WINDOW])
    except Exception as exc:
        logger.warning("recovery_listing_failed error=%s", exc)
        return None, None
    return run_ids, states


async def run_recovery_cycle(
    orchestrator: Any,
    store: CheckpointStore,
    *,
    stale_after_seconds: float,
    resume_after_seconds: float | None = None,
    tenant_id: str | None = None,
    lock: Any | None = None,
    max_resume_attempts: int | None = None,
) -> tuple[RecoveryReport, StaleSweepReport]:
    """Run both halves of recovery once: resume, then fail what is wedged.

    The two sweeps are complementary and belong in the same cycle. Resuming
    first gives a merely-interrupted run its chance to finish; the stale sweep
    then closes out whatever still has not moved, so a wedged run becomes a
    visible ``failed`` instead of an eternally ``running`` ghost that every
    liveness probe reports as healthy.

    Neither sweep can abort the other: a store hiccup during the resume pass
    must not cost the deployment its stale detection, and vice versa.

    **One read for both.** The resumable page is listed once and its liveness
    (status, lease, last progress) is read once, in a single statement on a store
    that supports it; both sweeps decide from that projection. They used to list
    the page twice and load each run once per sweep. The stale sweep still judges
    a run on its fresh row before failing it, and leaves out the runs the resume
    pass just re-entered.

    Args:
        orchestrator: Object exposing ``process(query, context=..., run_id=...,
            resume=True)``.
        store: The shared checkpoint store.
        stale_after_seconds: Progress-silence threshold for the stale sweep.
        resume_after_seconds: Progress-silence threshold before a run that
            carries no lease is re-entered. ``None`` reads
            ``recovery_resume_after_seconds`` from the orchestration settings.
            Leased runs are governed by their lease instead.
        tenant_id: Optional tenant scope.
        lock: Optional cross-replica mutex for the resume pass.
        max_resume_attempts: See :func:`resume_interrupted_runs`.

    Returns:
        The two reports, in ``(resume, stale)`` order. A sweep that raised
        yields an empty report rather than propagating.
    """
    resumed = RecoveryReport()
    stale = StaleSweepReport()
    if resume_after_seconds is None:
        resume_after_seconds = _configured_resume_after_seconds()
    run_ids, states = await _list_and_project(store, tenant_id)
    try:
        resumed = await resume_interrupted_runs(
            orchestrator,
            store,
            tenant_id=tenant_id,
            lock=lock,
            min_idle_seconds=resume_after_seconds,
            run_ids=run_ids,
            states=states,
            max_resume_attempts=max_resume_attempts,
        )
    except Exception as exc:
        logger.warning("recovery_resume_sweep_failed error=%s", exc)
    try:
        stale = await sweep_stale_runs(
            store,
            max_age_seconds=stale_after_seconds,
            tenant_id=tenant_id,
            run_ids=run_ids,
            states=states,
            exclude=resumed.resumed,
        )
    except Exception as exc:
        logger.warning("recovery_stale_sweep_failed error=%s", exc)
    return resumed, stale


async def recovery_sweep_loop(
    orchestrator: Any,
    store: CheckpointStore,
    *,
    interval_seconds: float,
    stale_after_seconds: float,
    resume_after_seconds: float | None = None,
    tenant_id: str | None = None,
    lock_factory: Any | None = None,
    max_cycles: int | None = None,
    max_burst_cycles: int = MAX_BURST_CYCLES,
) -> None:
    """Run :func:`run_recovery_cycle` on a fixed interval until cancelled.

    Recovery that only fires at boot leaves every post-startup wedge to the
    next restart. This is the always-on half: a background task the app
    lifespan owns and cancels on shutdown.

    A failing cycle is logged and the loop continues — the whole point is to
    survive the conditions that make sweeps fail.

    **A backlog does not wait for the interval.** A cycle re-enters at most
    ``max_runs`` runs; when it did resume some and eligible runs remain, the next
    cycle starts at once instead of after the full interval (300 s by default,
    which turned a backlog of a few hundred runs into hours). Only a cycle that
    *resumed* something counts as progress, so runs that keep failing or stay
    leased fall back to the normal pace, and at most ``max_burst_cycles`` cycles
    run back to back before the loop sleeps.

    Args:
        orchestrator: Object exposing ``process(..., resume=True)``.
        store: The shared checkpoint store.
        interval_seconds: Delay between cycles. Must be > 0.
        stale_after_seconds: Progress-silence threshold for the stale sweep.
        resume_after_seconds: Progress-silence threshold before a run is
            re-entered; ``None`` reads the configured default.
        tenant_id: Optional tenant scope.
        lock_factory: Optional zero-arg callable returning a fresh
            cross-replica lock for each cycle (``None`` disables exclusion).
        max_cycles: Stop after this many cycles instead of running forever
            (tests). ``None`` runs until cancelled.
        max_burst_cycles: Most cycles run back to back while a backlog remains.

    Raises:
        ValueError: ``interval_seconds`` is not positive — an unbounded busy
            loop is never the intended configuration.
    """
    if interval_seconds <= 0:
        raise ValueError("interval_seconds must be positive")
    cycle = 0
    burst = 0
    while max_cycles is None or cycle < max_cycles:
        cycle += 1
        backlog_drained = True
        lock = None
        if lock_factory is not None:
            try:
                lock = lock_factory()
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("recovery_lock_factory_failed error=%s", exc)
        try:
            resumed, stale = await run_recovery_cycle(
                orchestrator,
                store,
                stale_after_seconds=stale_after_seconds,
                resume_after_seconds=resume_after_seconds,
                tenant_id=tenant_id,
                lock=lock,
            )
            if resumed.resumed or resumed.failed or stale.stale:
                logger.info(
                    "recovery_cycle resumed=%d failed=%d stale=%d backlog=%d",
                    len(resumed.resumed),
                    len(resumed.failed),
                    len(stale.stale),
                    resumed.backlog,
                )
            backlog_drained = not (resumed.backlog and resumed.resumed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("recovery_cycle_failed error=%s", exc)
        if max_cycles is not None and cycle >= max_cycles:
            return
        if not backlog_drained and burst < max_burst_cycles:
            burst += 1
            await asyncio.sleep(0)  # yield to the loop, then go again
            continue
        burst = 0
        await asyncio.sleep(interval_seconds)


__all__ = [
    "DEFAULT_RESUME_CONCURRENCY",
    "INSPECT_WINDOW",
    "MAX_BURST_CYCLES",
    "RecoveryReport",
    "StaleSweepReport",
    "last_progress_at",
    "recovery_sweep_loop",
    "resume_interrupted_runs",
    "run_recovery_cycle",
    "sweep_stale_runs",
]
