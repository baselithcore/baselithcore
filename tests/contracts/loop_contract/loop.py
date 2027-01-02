"""How the suite describes one execution loop."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .script import Point, Script


def _never(_value: Any) -> bool:
    return False


@dataclass(frozen=True)
class Loop:
    """One execution loop, how to run it and how it says what happened.

    The ``says_*`` predicates read the value the loop *returned*: a loop may end
    a run by raising or by a result that states the outcome, and both keep the
    guarantee. A result that looks like an answer does not.

    Attributes:
        name: Key of the loop in the matrix, the baseline and the documentation.
        run: Runs the real loop on a script, to its end.
        sites: ``file::qualified function`` of every loop body this row covers.
        points: Where a fault can reach it: its model calls, its tool calls.
        recorded: The points the loop records on the checkpoint, so where it can
            find out that another executor took the run.
        capped: The points where a cap of the request can be passed, when they are
            not the same as ``points``.
        counts_steps: Each of its steps counts as an iteration of the request.
        says_failed: The returned value states that the run failed.
        says_over_budget: The returned value states that a cap ended the run.
        says_paused: The returned value states that the run waits for a person.
        says_tool_failed: The returned value states that the tool call failed.
        told_model: The model was given the failed call marked as an error.
        shows: Text the loop hands on for a later prompt, besides the prompts
            the scripted model received.
        outside_content: How text from outside reaches the loop.
        tool_failures: The ways a tool can fail that this loop can see.
        not_applicable: Guarantee to the plain reason it cannot be asked of this
            loop. Every guarantee is either checked or listed here.
    """

    name: str
    run: Callable[[Script], Awaitable[Any]]
    sites: tuple[str, ...]
    points: tuple[Point, ...] = ("model", "tool")
    recorded: tuple[Point, ...] = ("model", "tool")
    capped: tuple[Point, ...] | None = None
    counts_steps: bool = False
    says_failed: Callable[[Any], bool] = _never
    says_over_budget: Callable[[Any], bool] = _never
    says_paused: Callable[[Any], bool] = _never
    says_tool_failed: Callable[[Any], bool] = _never
    told_model: Callable[[Script], bool] = _never
    shows: Callable[[Any], list[str]] = lambda _value: []
    outside_content: tuple[str, ...] = ("result", "failure")
    tool_failures: tuple[str, ...] = ("raise", "refuse")
    not_applicable: Mapping[str, str] = field(default_factory=dict)


#: Reasons shared by several loops.
NO_TOOL = "it calls no tool"
CALLERS_WORK = (
    "the work is the caller's own function, which makes, gates and records its calls"
)
NO_TOOL_REASONS = {
    "approval": NO_TOOL,
    "ledger": NO_TOOL,
    "envelope": NO_TOOL,
    "tool_failure": NO_TOOL,
}
RECORDS_NOTHING = "it records nothing on the checkpoint, so it has nothing to lose"
