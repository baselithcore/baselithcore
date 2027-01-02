"""Stop every run of the deployment, of a tenant or of an agent, and hold it.

Cancelling a run needs its id (:mod:`baselith.core.orchestration.run_cancel`). A
*stop* does not: it names what must not run, it also holds for the runs that
start after it, and it stays until somebody lifts it.

**Where it is kept.** One Redis hash, next to the run-control channel of
:mod:`baselith.core.orchestration.run_events_bridge`. Every process with the
bridge on holds a copy in memory (:class:`StopFlags`): it reads the hash when it
subscribes, when a change is announced and every few seconds, so a message that
was lost costs seconds and a step costs no round trip.

**How it takes effect.** A process that reads a new stop cancels the runs it
covers, on the path an operator's cancel takes, so a call to another system that
was in flight keeps the state the tool ledger gave it and is never recorded as
one that did not happen. The copy is read again when a run starts, when its agent
is known, at every loop step and before every tool call
(:func:`~baselith.core.orchestration.run_control.check_stop`), which also covers
what runs without a checkpoint.

**What a confirmation means.** :func:`set_stop` reports the stop as confirmed only
when every process that heard it answered that it holds it, and no run is left
with a live lease in a process that did not answer. That second check is what
finds a process whose bridge is off. Such a process with no run at that moment
leaves no trace anywhere: the bridge has to be on in all of them.

**When Redis cannot be read.** The last copy stays in force. Runs it does not
cover go on, and an error is logged, unless ``BASELITH_RUN_STOP_FAIL_CLOSED`` is
on: then every run stops once the copy is older than :data:`STALE_AFTER_SECONDS`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.run_control import MAX_REASON_LENGTH

logger = get_logger(__name__)

#: Redis hash of the stops in force: one field per stop, plus :data:`_REVISION`.
STOPS_KEY = "control:run-stops"
#: Counts the changes, so a copy can tell a lifted stop from a lost one.
_REVISION = "revision"

#: Seconds between two reads of the hash when nothing is announced.
REFRESH_SECONDS = 5.0
#: Age past which a copy no longer says what is in force.
STALE_AFTER_SECONDS = 15.0
_READ_TIMEOUT_SECONDS = 2.0
_LOG_EVERY_SECONDS = 60.0

#: Pauses between looks at the runs nobody has answered for.
_CONFIRM_DELAYS = (0.0, 0.2, 0.5, 1.0)


class StopChannelOffError(RuntimeError):
    """This process has no bridge, so a stop would reach no other process."""


class StopStoreError(RuntimeError):
    """Redis could not be read or written: read the stops before relying on one."""


@dataclass(frozen=True)
class RunStop:
    """One stop in force.

    Attributes:
        tenant_id: Only the runs of this tenant; ``None`` for every tenant.
        agent: Only this agent, by intent, plugin or agent name; ``None`` for all.
        reason: The operator's text. Audit trail and administrators only.
        created_by: Who set it.
        created_at: When (Unix seconds).
        by_platform: Set by the platform, so not the tenant's to lift or replace.
            A stored stop that does not say counts as one.
    """

    tenant_id: str | None = None
    agent: str | None = None
    reason: str | None = None
    created_by: str | None = None
    created_at: float = 0.0
    by_platform: bool = True

    @property
    def stop_id(self) -> str:
        """The same id for the same scope and setter: a second stop replaces it.

        The platform's stop of a tenant and the tenant's own are two, and both hold.
        """
        if self.tenant_id is None and self.agent is None:
            return "global"
        own = [] if self.by_platform else ["tenant"]
        scope = json.dumps([self.tenant_id, self.agent, *own])
        return hashlib.sha256(scope.encode()).hexdigest()[:16]

    @property
    def label(self) -> str:
        """The scope in words."""
        parts = []
        if self.agent is not None:
            parts.append(f"agent {self.agent}")
        if self.tenant_id is not None:
            parts.append(f"tenant {self.tenant_id}")
        return ", ".join(parts) or "every run"

    def covers(self, tenant_id: str | None, agents: Iterable[str]) -> bool:
        """Whether a run of ``tenant_id`` in which ``agents`` work must stop."""
        return (self.tenant_id is None or self.tenant_id == tenant_id) and (
            self.agent is None or self.agent in agents
        )


@dataclass(frozen=True)
class StopReport:
    """What became of a stop that was set.

    Attributes:
        stop: The stop; it is in force whatever the rest says.
        processes: How many processes the announcement reached.
        confirmed_processes: How many of them answered that they hold it.
        unconfirmed_runs: Runs still executing in a process that did not answer.
        runs_checked: False when the running runs could not all be looked at.
    """

    stop: RunStop
    processes: int
    confirmed_processes: int
    unconfirmed_runs: list[str] = field(default_factory=list)
    runs_checked: bool = True

    @property
    def confirmed(self) -> bool:
        """Whether nothing is known to go on under the stop."""
        return (
            self.processes > 0
            and self.confirmed_processes >= self.processes
            and not self.unconfirmed_runs
            and self.runs_checked
        )


class StopFlags:
    """This process's copy of the stops in force."""

    def __init__(self, client: Any, *, fail_closed: bool | None = None) -> None:
        """
        Args:
            client: Async Redis client returning ``str``.
            fail_closed: Stop everything when Redis cannot be read; ``None`` reads
                ``BASELITH_RUN_STOP_FAIL_CLOSED``.
        """
        from baselith.core.utils.env_flags import env_bool

        self._client = client
        self._fail_closed = (
            env_bool("BASELITH_RUN_STOP_FAIL_CLOSED", False)
            if fail_closed is None
            else fail_closed
        )
        self._stops: dict[str, RunStop] = {}
        self.revision = 0
        self._read_at: float | None = None
        self._logged_at: float | None = None
        self._lock = asyncio.Lock()

    def all(self) -> list[RunStop]:
        """The stops in force, oldest first."""
        return sorted(self._stops.values(), key=lambda stop: stop.created_at)

    def get(self, stop_id: str) -> RunStop | None:
        """The stop with this id, if it is in force."""
        return self._stops.get(stop_id)

    @property
    def stale(self) -> bool:
        """Whether the copy is too old to trust, or was never read."""
        return (
            self._read_at is None
            or time.monotonic() - self._read_at > STALE_AFTER_SECONDS
        )

    def match(self, tenant_id: str | None, agents: Iterable[str]) -> str | None:
        """Why a run must stop, or ``None``. Reads memory only.

        The text can reach the run's user, so it carries the scope's kind and
        never the operator's reason or another name.
        """
        names = frozenset(agents)
        if any(stop.covers(tenant_id, names) for stop in self._stops.values()):
            return "stopped by an administrator"
        if self._fail_closed and self.stale:
            return "stopped: the emergency stops cannot be read"
        return None

    async def refresh(self) -> bool:
        """Read the hash again; False (the copy is kept) when that failed."""
        async with self._lock:
            try:
                async with asyncio.timeout(_READ_TIMEOUT_SECONDS):
                    raw = await self._client.hgetall(STOPS_KEY)
                    await self._adopt(raw)
            except Exception as exc:
                self._report_unreadable(exc)
                return False
            if self._logged_at is not None:
                logger.warning("run_stops_readable_again")
                self._logged_at = None
            self._read_at = time.monotonic()
            return True

    async def _adopt(self, raw: Mapping[str, str]) -> None:
        """Take what Redis holds, or give it back what it lost."""
        revision = int(raw.get(_REVISION) or 0)
        stops = {
            stop_id: _load(text)
            for stop_id, text in raw.items()
            if stop_id != _REVISION
        }
        if revision < self.revision:
            # Every change raises the count, a lift included. A lower one is a
            # Redis that lost the hash (restart, eviction), not a lifted stop.
            stops = {**self._stops, **stops}
            logger.error("run_stops_restored", extra={"stops": len(stops)})
            revision = self.revision
            fields = {stop_id: _dump(stop) for stop_id, stop in stops.items()}
            await self._client.hset(
                STOPS_KEY, mapping={**fields, _REVISION: str(revision)}
            )
        self._stops, self.revision = stops, revision

    def _report_unreadable(self, exc: Exception) -> None:
        now = time.monotonic()
        if self._logged_at is not None and now - self._logged_at < _LOG_EVERY_SECONDS:
            return
        self._logged_at = now
        logger.error(
            "run_stops_unreadable",
            extra={
                "error": f"{type(exc).__name__}: {exc}",
                "effect": "every run stops"
                if self._fail_closed
                else "runs go on; a new stop does not reach this process",
            },
        )

    async def change(self, stop: RunStop, *, lift: bool = False) -> None:
        """Write one stop, or remove it, and read the result back.

        Raises:
            StopStoreError: Redis could not be read or refused the change.
        """
        # Read first: a hash Redis lost must be whole again before it counts on.
        if not await self.refresh():
            raise StopStoreError("the stops cannot be read from Redis")
        try:
            async with asyncio.timeout(_READ_TIMEOUT_SECONDS):
                async with self._client.pipeline(transaction=True) as pipe:
                    if lift:
                        pipe.hdel(STOPS_KEY, stop.stop_id)
                    else:
                        pipe.hset(STOPS_KEY, stop.stop_id, _dump(stop))
                    pipe.hincrby(STOPS_KEY, _REVISION, 1)
                    await pipe.execute()
        except Exception as exc:
            raise StopStoreError(f"Redis refused the change: {exc}") from exc
        if not await self.refresh():
            raise StopStoreError("the change was sent but could not be read back")


def _dump(stop: RunStop) -> str:
    return json.dumps(asdict(stop))


def _load(text: str) -> RunStop:
    """Read one stop; a field a newer release added is left out."""
    known = RunStop.__dataclass_fields__
    return RunStop(**{k: v for k, v in json.loads(text).items() if k in known})


def _bridge() -> Any:
    from baselith.core.orchestration.run_events_bridge import get_active_bridge

    bridge = get_active_bridge()
    if bridge is None or bridge.stops is None:
        raise StopChannelOffError("the run-events bridge is off in this process")
    return bridge


async def list_stops() -> list[RunStop]:
    """The stops in force, read from Redis.

    Raises:
        StopChannelOffError: The bridge is off in this process.
        StopStoreError: Redis could not be read.
    """
    stops: StopFlags = _bridge().stops
    if not await stops.refresh():
        raise StopStoreError("the stops cannot be read from Redis")
    return stops.all()


async def set_stop(
    store: Any | None,
    *,
    tenant_id: str | None = None,
    agent: str | None = None,
    reason: str | None = None,
    principal: str,
    by_platform: bool = True,
    auth_method: str = "api_key_or_bearer",
) -> StopReport:
    """Put a stop in force and find out who obeys it.

    Args:
        store: The checkpoint store, to look for runs nobody answered for;
            ``None`` when the deployment keeps none.
        tenant_id: Only this tenant's runs.
        agent: Only this agent's runs.
        reason: Free text for the audit trail.
        principal: The authenticated identity asking. Whether it may is the
            caller's decision.
        by_platform: Whether that identity is the platform's. False for a tenant's
            own administrator.
        auth_method: How ``principal`` authenticated.

    Returns:
        The report. Read :attr:`StopReport.confirmed` before telling anybody that
        the runs have stopped.

    Raises:
        StopChannelOffError: The bridge is off in this process.
        StopStoreError: The stop could not be written, or not read back: it may or
            may not be in force.
    """
    stop = RunStop(
        tenant_id=tenant_id,
        agent=agent,
        reason=reason[:MAX_REASON_LENGTH] if reason else None,
        created_by=principal,
        created_at=time.time(),
        by_platform=by_platform,
    )
    details: dict[str, Any] = {"auth_method": auth_method}
    try:
        bridge = _bridge()
        await bridge.stops.change(stop)
        processes, answers = await bridge.announce_stops()
        unconfirmed, checked = await _unconfirmed_runs(store, stop, answers)
    except Exception as exc:
        details["outcome"] = type(exc).__name__
        await _audit(stop, "stop", principal, details, success=False)
        raise
    report = StopReport(stop, processes, len(answers), unconfirmed, checked)
    details |= {
        "outcome": "confirmed" if report.confirmed else "not_confirmed",
        "processes": processes,
        "confirmed_processes": len(answers),
        "unconfirmed_runs": len(unconfirmed),
    }
    await _audit(stop, "stop", principal, details, success=report.confirmed)
    return report


async def lift_stop(
    stop: RunStop, *, principal: str, auth_method: str = "api_key_or_bearer"
) -> None:
    """Take ``stop`` out of force. A process that misses it learns it in seconds.

    Raises:
        StopChannelOffError: The bridge is off in this process.
        StopStoreError: Redis refused the change: the stop may still hold.
    """
    details: dict[str, Any] = {"auth_method": auth_method}
    try:
        bridge = _bridge()
        await bridge.stops.change(stop, lift=True)
        await bridge.announce_stops()
    except Exception as exc:
        details["outcome"] = type(exc).__name__
        await _audit(stop, "lift", principal, details, success=False)
        raise
    details["outcome"] = "lifted"
    await _audit(stop, "lift", principal, details, success=True)


async def _unconfirmed_runs(
    store: Any | None, stop: RunStop, answers: list[dict[str, Any]]
) -> tuple[list[str], bool]:
    """Runs leased to a process that did not answer, and whether all were seen.

    A lease names the process that holds it. Which agent works in such a run is
    not known here, so a stop for one agent counts every run of its tenant.
    """
    from baselith.core.db.connection import system_tenant_scope
    from baselith.core.orchestration.checkpoint import (
        MAX_RESUMABLE_LIMIT,
        STATUS_RUNNING,
    )
    from baselith.core.orchestration.checkpoint_projection import project_run_states

    if store is None:
        return [], True
    obeying = {str(answer.get("process")) for answer in answers}
    left: list[str] = []
    for delay in _CONFIRM_DELAYS:
        # A run that was ending when the stop was set gets the time to end.
        await asyncio.sleep(delay)
        try:
            with system_tenant_scope():
                page = await store.list_resumable(
                    stop.tenant_id, limit=MAX_RESUMABLE_LIMIT
                )
                states = await project_run_states(store, page)
        except Exception as exc:
            logger.error("run_stop_runs_unreadable", extra={"error": str(exc)})
            return [], False
        left = [
            run_id
            for run_id, state in states.items()
            if state.status == STATUS_RUNNING
            and state.lease_live()
            and str(state.owner).rpartition(":")[0] not in obeying
        ]
        if len(page) >= MAX_RESUMABLE_LIMIT:
            return left, False
        if not left:
            break
    return left, True


async def _audit(
    stop: RunStop,
    action: str,
    principal: str,
    details: dict[str, Any],
    *,
    success: bool,
) -> None:
    """Record the change on the audit trail; never fails it."""
    if action == "stop" and stop.reason:
        details["reason"] = stop.reason
    if stop.agent is not None:
        details["agent"] = stop.agent
    details["set_by_platform"] = stop.by_platform
    try:
        from baselith.core.observability.audit import AuditEventType, get_audit_logger

        await get_audit_logger().log(
            AuditEventType.RUN_STOP,
            user_id=principal,
            resource=stop.label,
            action=action,
            tenant_id=stop.tenant_id,
            details=details,
            success=success,
        )
    except Exception:  # pragma: no cover - observability must not lose a stop
        logger.warning("run_stop_audit_failed stop=%s", stop.stop_id, exc_info=True)


__all__ = [
    "REFRESH_SECONDS",
    "STALE_AFTER_SECONDS",
    "STOPS_KEY",
    "RunStop",
    "StopChannelOffError",
    "StopFlags",
    "StopReport",
    "StopStoreError",
    "lift_stop",
    "list_stops",
    "set_stop",
]
