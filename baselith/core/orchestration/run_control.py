"""Which runs execute in this process, and how an operator stops one.

A durable run is addressable (``run_id``) but, until now, not *stoppable*: the
only way out of a live run was closing the client connection that started it or
killing the process. This module is the missing handle.

Every orchestrated attempt registers the task that executes it
(:meth:`RunControl.attach`, called where the attempt's checkpoint is opened) and
unregisters when the attempt ends (:meth:`RunControl.detach`, called from
:meth:`~baselith.core.orchestration.checkpoint_lease.LeaseHolder.end_attempt`).
:meth:`RunControl.request_cancel` then cancels that task. Nothing new stops the
work: the cancellation travels the same ``asyncio`` path a client disconnect
does, so an in-flight provider call, an awaited async tool and the fan-out
siblings of a parallel step all stop where they are awaiting. A tool that is
running on a **thread** cannot be interrupted (it finishes and its result is
discarded), and a remote MCP tool is not told to stop.

**A clean outcome instead of a torn connection.** The cancelled task is very
often the task serving the caller's own HTTP request (a resumed run is executed
inside ``POST /approvals/{run_id}/resume``). Re-raising ``CancelledError`` out
of it would surface as a dropped connection. When the cancellation was an
operator's and nothing else cancelled the task, the failure path calls
:meth:`RunControl.absorb_cancel`, which ``uncancel()``s the task so the run can
return a structured "cancelled" result. Any other cancellation (shutdown,
client disconnect, request timeout) is untouched and still propagates.

**A message for a run** reaches it through the same entry (:meth:`RunControl.
add_message`): the executing attempt's own checkpoint manager stores it, so it
queues behind the run's other writes instead of competing with them for the
checkpoint's version.

**A stop** covers runs nobody named (:mod:`baselith.core.orchestration.run_stops`).
With the Redis bridge on, :attr:`RunControl.stops` is this process's copy of those
in force. It is read in memory when it changes (:meth:`RunControl.apply_stops`),
when a run is registered, and at every control point: :func:`check_stop` at each
loop step, :func:`gate_stop` before each tool call. A registered run is cancelled,
as above; anything else gets a :class:`RunStoppedError`.

The registry is per process. Reaching a run that executes on another replica
goes through the Redis control channel of
:mod:`baselith.core.orchestration.run_events_bridge`; see
:mod:`baselith.core.orchestration.run_cancel` and
:mod:`baselith.core.orchestration.run_messages` for the decisions.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.run_inbox import RunFinishedError

logger = get_logger(__name__)

#: Message carried by the ``Task.cancel()`` an operator request issues.
CANCEL_MESSAGE = "baselith.run_cancel"

#: Longest operator-supplied reason kept (log and audit trail only).
MAX_REASON_LENGTH = 500

#: What :meth:`RunControl.request_cancel` did.
#:
#: * ``signalled`` — the run is local and its task was cancelled (or had been
#:   already: a repeated request is a no-op, never a second cancellation);
#: * ``unknown`` — no attempt of this run executes in this process;
#: * ``finished`` — the attempt is local but past the point a cancel can still
#:   change anything (its checkpoint is already completed, failed or paused).
CancelOutcome = Literal["signalled", "unknown", "finished"]


class RunStoppedError(RuntimeError):
    """An administrator stopped what was about to run."""


@dataclass
class ActiveRun:
    """One attempt executing in this process."""

    task: asyncio.Task[Any]
    checkpoint: Any
    owner: str | None
    tenant_id: str | None
    requested: bool = False
    reason: str | None = None
    manager: Any = None
    #: What an administrator may call the agents at work in it.
    agents: frozenset[str] = frozenset()


class RunControl:
    """Registry of the attempts running in this process (one entry per run)."""

    def __init__(self) -> None:
        self._active: dict[str, ActiveRun] = {}
        #: The stops in force (``StopFlags``), while the bridge is on.
        self.stops: Any = None

    def attach(self, manager: Any) -> None:
        """Register the calling task as the executor of ``manager``'s run.

        Called from the task that will execute the run, once its checkpoint is
        open. Without a running task there is nothing to cancel and nothing is
        registered.
        """
        task = asyncio.current_task()
        if task is None:
            return
        checkpoint = manager.checkpoint
        self._active[manager.run_id] = ActiveRun(
            task=task,
            checkpoint=checkpoint,
            owner=getattr(manager, "owner", None),
            tenant_id=getattr(checkpoint, "tenant_id", None),
            manager=manager,
        )
        self.apply_stops()

    def name_agents(self, *names: str | None) -> None:
        """Record which agents work in the run the calling task executes."""
        if self.stops is None:
            return
        task = asyncio.current_task()
        for active in self._active.values():
            if active.task is task:
                active.agents |= {name for name in names if name}

    def apply_stops(self) -> None:
        """Cancel every run registered here that a stop in force covers."""
        if self.stops is None:
            return
        for run_id, active in list(self._active.items()):
            why = self.stops.match(active.tenant_id, active.agents)
            if why is not None:
                self.request_cancel(run_id, why)

    def detach(self, run_id: str, owner: str | None) -> None:
        """Unregister the attempt that ``owner`` ran (a newer attempt is kept)."""
        active = self._active.get(run_id)
        if active is not None and active.owner == owner:
            del self._active[run_id]

    def is_local(self, run_id: str) -> bool:
        """Whether an attempt of ``run_id`` executes in this process."""
        return run_id in self._active

    def request_cancel(self, run_id: str, reason: str | None = None) -> CancelOutcome:
        """Cancel the task executing ``run_id``, once.

        Idempotent: asking again returns ``signalled`` without cancelling the
        task a second time (two cancellations would make the run's failure
        path treat it as someone else's cancellation and re-raise).
        """
        active = self._active.get(run_id)
        if active is None:
            return "unknown"
        if active.requested:
            return "signalled"
        # The in-memory checkpoint moves to its terminal status before the
        # attempt unwinds; past that point a cancel would only tear down the
        # tail (output guard, lease release) of a run that already ended.
        if getattr(active.checkpoint, "status", "running") != "running":
            return "finished"
        active.requested = True
        active.reason = reason[:MAX_REASON_LENGTH] if reason else None
        logger.info(
            "run_cancel_requested",
            extra={
                "run_id": run_id,
                "tenant_id": active.tenant_id,
                "has_reason": active.reason is not None,
            },
        )
        _cancel_task(active.task)
        return "signalled"

    async def add_message(self, run_id: str, entry: dict[str, Any]) -> bool:
        """Store a user's message on ``run_id``, if this process executes it.

        Runs on the executing task's loop and in a copy of its context, so the
        write is made as every other write of the run is, whoever asked. Once
        started it is never cancelled with its caller: a save cut in half would
        leave the run holding a version the store has already moved past.

        Returns:
            False when no attempt of the run executes here.

        Raises:
            RunFinishedError: The run ended, or was told to stop.
            RunInboxFullError: The run holds as many messages as it takes.
            CheckpointConflictError: The run is executed elsewhere now.
        """
        active = self._active.get(run_id)
        if active is None:
            return False
        if active.requested:
            raise RunFinishedError(run_id)
        # A copy: the original can be entered right now, by the run itself.
        context = active.task.get_context().copy()
        saved = context.run(
            asyncio.run_coroutine_threadsafe,
            active.manager.add_user_message(entry),
            active.task.get_loop(),
        )
        await asyncio.shield(asyncio.wrap_future(saved))
        return True

    def cancel_requested(self, run_id: str) -> bool:
        """Whether an operator asked to cancel ``run_id`` in this process."""
        active = self._active.get(run_id)
        return active is not None and active.requested

    def absorb_cancel(self, run_id: str | None) -> bool:
        """Turn the operator's cancellation of the calling task into a result.

        Returns True — after ``uncancel()`` — only when every condition holds:
        the run is registered here, an operator asked for the cancel, the
        calling task is the registered one, and the operator's request is the
        **only** cancellation the task has received. Otherwise False and the
        caller re-raises, exactly as before this existed.
        """
        active = self._active.get(run_id) if run_id else None
        if active is None or not active.requested:
            return False
        task = asyncio.current_task()
        if task is None or task is not active.task or task.cancelling() != 1:
            return False
        task.uncancel()
        return True


def _cancel_task(task: asyncio.Task[Any]) -> None:
    """``task.cancel()`` from whichever thread asked (loops are not thread-safe)."""
    loop = task.get_loop()
    try:
        same_loop = asyncio.get_running_loop() is loop
    except RuntimeError:
        same_loop = False
    if same_loop:
        task.cancel(CANCEL_MESSAGE)
    else:
        loop.call_soon_threadsafe(task.cancel, CANCEL_MESSAGE)


def _stopped(context: Mapping[str, Any]) -> tuple[str | None, bool]:
    """``(why, cancelled)``: why what runs here must stop, if a stop covers it.

    ``cancelled`` says that it is a run registered here, and its task is told.
    """
    control = _control
    if control is None or control.stops is None:
        return None, False
    from baselith.core.context import get_current_plugin
    from baselith.core.observability.agent_spans import (
        current_agent_id,
        current_agent_name,
    )
    from baselith.core.orchestration.budget_context import get_request_gate
    from baselith.core.orchestration.hook_identity import (
        ambient_tenant,
        current_hook_scope,
    )

    agents = {
        context.get("agent_id"),
        current_hook_scope().agent_id,
        current_agent_id(),
        current_agent_name(),
        get_current_plugin(),
    }
    why = control.stops.match(
        context.get("tenant_id") or ambient_tenant(), agents - {None}
    )
    if why is None:
        return None, False
    gate = get_request_gate()
    checkpoint = context.get("checkpoint") or (gate.checkpoint if gate else None)
    run_id = getattr(checkpoint, "run_id", None)
    told = run_id is not None and control.request_cancel(run_id, why) == "signalled"
    return why, told


def check_stop(context: Mapping[str, Any] | None = None) -> None:
    """Obey the stops in force at a loop step. Reads memory only.

    A registered run is cancelled, which takes effect at its next ``await``.

    Raises:
        RunStoppedError: A stop covers something that is not a registered run.
    """
    why, cancelled = _stopped(context or {})
    if why is not None and not cancelled:
        raise RunStoppedError(why)


async def gate_stop(context: Mapping[str, Any]) -> None:
    """Obey the stops in force before a tool runs: under one, this never returns.

    Raises:
        RunStoppedError: A stop covers the call.
    """
    why, cancelled = _stopped(context)
    if why is None:
        return
    if cancelled:
        await asyncio.sleep(0)  # where the run's own task receives its cancellation
    raise RunStoppedError(why)


_control: RunControl | None = None


def get_run_control() -> RunControl:
    """Process-wide registry shared by the run paths and the operator routes."""
    global _control
    if _control is None:
        _control = RunControl()
    return _control


def reset_run_control() -> None:
    """Reset the singleton (tests)."""
    global _control
    _control = None


__all__ = [
    "CANCEL_MESSAGE",
    "MAX_REASON_LENGTH",
    "ActiveRun",
    "CancelOutcome",
    "RunControl",
    "RunStoppedError",
    "check_stop",
    "gate_stop",
    "get_run_control",
    "reset_run_control",
]
