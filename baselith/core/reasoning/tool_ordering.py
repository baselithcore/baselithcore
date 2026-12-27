"""Which tool calls of one model turn may run at the same time.

A model writes every call of a turn before it sees any result. That makes the
calls independent of each other's *results*, not of each other's *effects*: a
turn that writes a file and then reads it, or edits it twice, means those calls
in the order it wrote them. Run together, the read can return the old content
and the second edit can land first, and nothing in the conversation says so.

So the loops overlap only calls that cannot disturb each other. A tool that
declares itself ``read_only`` overlaps with its neighbours; any other call runs
alone, after everything written before it and before everything written after
it::

    read(a) read(b) write(a) read(a)  ->  [read(a) read(b)] [write(a)] [read(a)]

A tool whose author declared no category counts as effectful, as it does for the
approval gate. ``ToolDefinition(concurrent=True)`` says that a tool with effects
is safe next to others (each call works on something of its own), and
``concurrent=False`` that a read-only one is not.

``ORCHESTRATOR_ORDERED_TOOL_CALLS=false`` overlaps every call of a turn.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.reasoning.react_types import ToolDefinition

__all__ = ["may_overlap", "overlap_groups"]


def _ordering_enabled() -> bool:
    from baselith.core.config.orchestration import get_orchestration_config

    return get_orchestration_config().ordered_tool_calls


def may_overlap(tool: ToolDefinition) -> bool:
    """Whether a call of ``tool`` may run while other calls of its turn do.

    Args:
        tool: The tool about to be called.

    Returns:
        What the tool declares in ``concurrent``, else whether it is read-only.
    """
    return tool.is_read_only if tool.concurrent is None else tool.concurrent


def overlap_groups[T](
    calls: Sequence[T], tool_of: Callable[[T], ToolDefinition]
) -> list[list[T]]:
    """Split one turn's calls into groups to run one after the other.

    The calls of one group may overlap. The groups, joined, are ``calls`` in the
    order the model wrote them.

    Args:
        calls: The approved calls of the turn.
        tool_of: The tool a call is for.

    Returns:
        The groups, none empty.
    """
    if len(calls) < 2 or not _ordering_enabled():
        return [list(calls)] if calls else []
    groups: list[list[T]] = []
    open_group = False
    for call in calls:
        overlaps = may_overlap(tool_of(call))
        if overlaps and open_group:
            groups[-1].append(call)
        else:
            groups.append([call])
        open_group = overlaps
    return groups
