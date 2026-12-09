"""Concurrent fan-out inside a durable (checkpointed) run — opt-in.

A durable run executes the independent units of its work one after the other:
the branches of a workflow ``PARALLEL`` node, the tool calls of one model turn,
the items of an ``ITERATION`` node. That is correct and slow (eight 50 ms
branches took 415 ms instead of 53 ms). The reason it is not the default is
not the checkpoint's replay: steps are keyed by *what* they are
(:mod:`baselith.core.orchestration.call_keys`), not by when they ran, and the
store serialises every write under one lock
(:class:`~baselith.core.orchestration.checkpoint_scope.ScopeHost`), so units
that overlap record exactly the steps they would have recorded in sequence.
The reasons are the three things overlap does change, handled here:

* **Replay cursors.** A checkpoint written before content-addressed keys
  (``<cursor>:<tool>:<hash>``) matches a step only at the position it was
  recorded at, which concurrent execution does not reproduce. A run that holds
  one stays sequential (:func:`concurrent_steps_allowed`).
* **A pause among siblings.** A unit that needs a person's approval is not a
  failure; the units already running finish their step (so it is recorded and
  replays on resume) and none starts another
  (:func:`run_durable_fanout`, :func:`restore_pause`).
* **Failure among siblings.** The first failure cancels and awaits the rest,
  here and in the non-durable paths alike.

Enable with ``ORCHESTRATOR_DURABLE_PARALLEL=true``. Off, nothing here changes
what a run does; it becomes the default in 2.0.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from baselith.core.utils.fanout import Halt, run_fanout

__all__ = [
    "concurrent_steps_allowed",
    "durable_parallel_enabled",
    "restore_pause",
    "run_durable_fanout",
]

#: Where the one-time scan of a manager's recorded steps is remembered.
_CACHE_ATTR = "_positional_steps"


def durable_parallel_enabled() -> bool:
    """Whether ``ORCHESTRATOR_DURABLE_PARALLEL`` asks for concurrent durable fan-out."""
    try:
        from baselith.core.config.orchestration import get_orchestration_config

        return bool(get_orchestration_config().durable_parallel)
    except Exception:  # silent-ok: unreadable config means the sequential default
        return False


def _holds_positional_steps(root: Any) -> bool:
    """Whether the run's recorded steps include one keyed by replay cursor.

    Scanned once per manager (a resumed pass builds a new one); steps recorded
    in this process are never positional.
    """
    cached = getattr(root, _CACHE_ATTR, None)
    if isinstance(cached, bool):
        return cached
    steps = getattr(getattr(root, "checkpoint", None), "steps", None)
    if not isinstance(steps, dict):
        return True  # a shape we cannot inspect: the sequential order is safe
    found = any(str(key).split(":", 1)[0].isdigit() for key in steps)
    try:
        setattr(root, _CACHE_ATTR, found)
    except AttributeError:  # silent-ok: a slotted double; the scan is just repeated
        pass
    return found


def concurrent_steps_allowed(checkpoint: Any | None) -> bool:
    """Whether this run's independent steps may overlap.

    Args:
        checkpoint: The run's manager or a child scope of it; ``None`` for a
            non-durable run (which always overlaps and does not ask).

    Returns:
        ``True`` with ``ORCHESTRATOR_DURABLE_PARALLEL`` on and a checkpoint
        that holds no positional (pre-content-addressed) step.
    """
    if checkpoint is None or not durable_parallel_enabled():
        return False
    root = getattr(checkpoint, "root", checkpoint)
    return not _holds_positional_steps(root)


async def restore_pause(checkpoint: Any | None) -> None:
    """Persist ``awaiting_approval`` again after siblings finished around a pause.

    Every recorded step marks the run ``running``. Units that were allowed to
    finish after another one paused would therefore leave a run that has a
    pending approval but is not listed as awaiting it.
    """
    restore = getattr(checkpoint, "restore_pause", None)
    if restore is not None:
        await restore()


async def run_durable_fanout[T](
    checkpoint: Any | None,
    factories: Sequence[Callable[[Halt], Awaitable[T]]],
    *,
    limit: int | None = None,
    parent: Halt | None = None,
) -> list[T]:
    """:func:`~baselith.core.utils.fanout.run_fanout` that treats approval as a pause.

    Args:
        checkpoint: The run's manager or scope (to re-assert a pause on).
        factories: One callable per unit, in the order their steps must draw
            cursors and occurrences.
        limit: At most this many units at once (``None``: all).
        parent: The enclosing fan-out's flag, if this one is nested.

    Returns:
        Each unit's result, in order.

    Raises:
        ApprovalPendingError: A unit paused for approval; the others finished
            their in-flight step first.
    """
    from baselith.core.orchestration.autonomy import ApprovalPendingError

    try:
        return await run_fanout(
            factories, limit=limit, drain=(ApprovalPendingError,), parent=parent
        )
    except ApprovalPendingError:
        await restore_pause(checkpoint)
        raise
