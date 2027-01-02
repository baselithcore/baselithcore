"""How a typed agent's tool calls actually run: off the loop, bounded, overlapped.

:mod:`baselith.core.agent._tool_dispatch` owns everything *around* a call — argument
validation, the enforcement chokepoint, rendering, the idempotency ledger.
This module owns the execution itself, and the three properties the ReAct
executor already had and the typed loop did not:

* **Off the event loop.** A synchronous tool ran inline, so one blocking HTTP
  client or file read stalled every other in-flight request in the process for
  its whole duration. ``tools=[fn]`` invites exactly such callables.
* **Bounded.** There was no per-call deadline anywhere in the typed loop, so a
  tool that never returned pinned the agent forever. The cap is shrunk to the
  ambient :class:`~baselith.core.orchestration.limits.LoopBudget`'s remaining wall clock
  so a tool cannot outlive the request whose result it is computing.
* **Overlapped, in order.** A provider emits every call of a multi-tool turn
  before seeing any result. Calls that cannot disturb each other overlap, so the
  turn pays the slowest and not the sum; a call with effects keeps its place in
  the order (:mod:`baselith.core.reasoning.tool_ordering`).

The gates stay strictly sequential ahead of execution: approval and budget
refusals are fail-closed and abort the turn, so a tool later in the turn must
not already have run when an earlier one is denied.

**Durable runs.** Given a
:class:`~baselith.core.orchestration.checkpoint.CheckpointManager`, each approved call
is recorded through ``run_step`` — the same step wrapper the ReAct loop uses —
so a resumed ``Agent.run`` replays the recorded observation instead of calling
the tool again, in whatever order the regenerated turn asks for it. Those turns
run their calls one at a time, as the ReAct loop does under a checkpoint, unless
``ORCHESTRATOR_DURABLE_PARALLEL`` is on: the calls then overlap exactly as they
do without a checkpoint. Replay does not depend on the order they ran in (a step
is keyed by its tool, arguments and occurrence), the occurrences are drawn up
front in emission order, and the store already serialises step saves.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from functools import partial
from typing import TYPE_CHECKING, Any

from baselith.core.agent._nested import (
    bind_call_scope,
    calling_agent,
    draw_call_scope,
)
from baselith.core.agent._reveal import capture_reveals
from baselith.core.agent._tool_dispatch import gate_tool_call, run_prepared_call
from baselith.core.orchestration.call_keys import CallOccurrences
from baselith.core.orchestration.durable_fanout import (
    concurrent_steps_allowed,
    run_durable_fanout,
)
from baselith.core.orchestration.governed_call import NOT_MADE, ToolCallRecord
from baselith.core.reasoning.react_tools import MAX_PARALLEL_TOOL_CALLS
from baselith.core.reasoning.tool_ordering import overlap_groups
from baselith.core.utils.concurrency import run_tool_call
from baselith.core.utils.fanout import Halt, run_fanout

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.agent.agent import Agent
    from baselith.core.reasoning.react import ToolDefinition
    from baselith.core.services.llm.tool_calling import ToolCall

__all__ = ["effective_tool_timeout", "execute_tool_calls", "invoke_tool"]


def effective_tool_timeout(agent: Agent[Any]) -> float | None:
    """Per-call deadline: the agent's cap, shrunk to what the budget has left.

    Args:
        agent: The agent whose ``tool_timeout`` applies.

    Returns:
        Seconds, or ``None`` for no deadline at all (no cap configured and no
        ambient budget).
    """
    try:
        from baselith.core.orchestration.budget_context import get_active_budget

        budget = get_active_budget()
        remaining = budget.remaining_seconds() if budget is not None else None
    except Exception:  # silent-ok: no readable budget = the static cap, never longer
        remaining = None

    cap = agent.tool_timeout
    if remaining is None:
        return cap
    if cap is None:
        return max(remaining, 0.001)
    return max(min(cap, remaining), 0.001)


async def invoke_tool(
    agent: Agent[Any], definition: ToolDefinition, call: ToolCall
) -> Any:
    """Call one tool and return its raw value.

    Cancelling on timeout stops the *await*, not a thread already running a
    synchronous tool — Python cannot interrupt one. The agent stops waiting
    and reports the timeout; a runaway thread is the tool's own to bound.

    Rendering the value for the model (JSON encoding, ``SkillResult``
    unpacking, truncation, the injection scan, the untrusted envelope) happens
    at the single seam in :mod:`baselith.core.agent._tool_dispatch`; doing any of it
    here would make this a second one.

    Args:
        agent: The owning agent, for its deadline.
        definition: The tool to run.
        call: What the model asked for.

    Returns:
        Whatever the tool returned.

    Raises:
        TimeoutError: The deadline elapsed.
    """
    arguments = dict(call.arguments or {})
    fn = definition.fn

    async def _run() -> Any:
        if inspect.iscoroutinefunction(fn):
            return await fn(**arguments)
        # The tool pool, not the default executor infrastructure shares; the
        # caller's tenant and principal travel with the call.
        result = await run_tool_call(fn, **arguments)
        # A sync callable can still return an awaitable (a partial wrapping a
        # coroutine function, say). Constructing a coroutine binds no loop, so
        # awaiting it here is correct even though the thread built it.
        return await result if inspect.isawaitable(result) else result

    # ``asyncio.timeout(None)`` is a no-op deadline: one path, not two.
    with calling_agent(agent, definition):
        async with asyncio.timeout(effective_tool_timeout(agent)):
            return await _run()


async def execute_tool_calls(
    agent: Agent[Any],
    calls: list[ToolCall],
    *,
    context: dict[str, Any],
    run_id: str | None,
    step_offset: int,
    occurrences: CallOccurrences | None = None,
    checkpoint: Any | None = None,
) -> list[tuple[str, bool]]:
    """Run one turn's calls and return ``(observation, is_error)`` in order.

    Each approved call draws its occurrence — how many identical calls the run
    already requested — before anything executes, from the checkpoint when
    there is one (so its step key and the ledger key inside it agree) and from
    ``occurrences`` otherwise. That, not the call's position, is what the
    ledger and the checkpoint key it by.

    Args:
        agent: The owning agent.
        calls: The calls the model emitted this turn.
        context: The gate context from ``gate_context``.
        run_id: Identifier shared by every attempt at this run.
        step_offset: Number of calls already made in this run; names only the
            legacy positional ledger key.
        occurrences: The run's occurrence counter; a fresh one when omitted.
        checkpoint: Optional
            :class:`~baselith.core.orchestration.checkpoint.CheckpointManager` that
            records each call as a replayable step.

    Returns:
        One ``(observation, is_error)`` pair per call, in the order asked.

    Raises:
        ApprovalPendingError: A durable human-in-the-loop pause.
        BudgetExceededError: A per-request cap was hit (fail-closed).
    """
    if not calls:
        return []

    # One audit record per call, written when it ends (see ``governed_call``).
    records = [ToolCallRecord() for _ in calls]
    try:
        return await _run_turn(
            agent,
            calls,
            records,
            context=context,
            run_id=run_id,
            step_offset=step_offset,
            occurrences=occurrences,
            checkpoint=checkpoint,
        )
    finally:
        for record in records:
            record.abandon(NOT_MADE)


async def _run_turn(
    agent: Agent[Any],
    calls: list[ToolCall],
    records: list[ToolCallRecord],
    *,
    context: dict[str, Any],
    run_id: str | None,
    step_offset: int,
    occurrences: CallOccurrences | None,
    checkpoint: Any | None,
) -> list[tuple[str, bool]]:
    """Gate the turn's calls in order, then run the approved ones."""
    outcomes: list[tuple[str, bool] | None] = [None] * len(calls)
    # (position, tool, the call as asked, the arguments to run with or None):
    # the call as asked keys the ledger and the checkpoint step, so a resumed
    # run that asks for it again replays it; a pre-hook's redaction only
    # changes what the tool receives.
    runnable: list[tuple[int, ToolDefinition, ToolCall, dict[str, Any] | None]] = []

    # Gate phase: strictly in order, nothing running yet.
    for position, call in enumerate(calls):
        definition, early, run_call = await gate_tool_call(
            agent, call, context, records[position]
        )
        if definition is None:
            assert early is not None
            outcomes[position] = early
            continue
        run_arguments = run_call.arguments if run_call is not call else None
        runnable.append((position, definition, call, run_arguments))

    if runnable and checkpoint is not None:
        tenant_id = _checkpoint_tenant(checkpoint)
        if len(runnable) > 1 and concurrent_steps_allowed(checkpoint):
            gate = asyncio.Semaphore(MAX_PARALLEL_TOOL_CALLS)
            # Drawn here, in emission order, before any call runs (identical
            # calls of one turn are interchangeable, so only the set matters).
            drawn = [
                checkpoint.next_occurrence(call.name, dict(call.arguments or {}))
                for _, _, call, _ in runnable
            ]
            units = list(zip(runnable, drawn, strict=True))
            for group in overlap_groups(units, lambda unit: unit[0][1]):
                overlapped = await run_durable_fanout(
                    checkpoint,
                    [
                        partial(
                            _checkpointed_unit,
                            agent,
                            checkpoint,
                            definition,
                            call,
                            run_id=run_id,
                            step=step_offset + position,
                            tenant_id=tenant_id,
                            run_arguments=run_arguments,
                            hook_context=context,
                            occurrence=occurrence,
                            gate=gate,
                            record=records[position],
                        )
                        for (
                            position,
                            definition,
                            call,
                            run_arguments,
                        ), occurrence in group
                    ],
                )
                for (unit, _), outcome in zip(group, overlapped, strict=True):
                    outcomes[unit[0]] = outcome
        else:
            for position, definition, call, run_arguments in runnable:
                outcomes[position] = await _run_checkpointed(
                    agent,
                    checkpoint,
                    definition,
                    call,
                    run_id=run_id,
                    step=step_offset + position,
                    tenant_id=tenant_id,
                    run_arguments=run_arguments,
                    hook_context=context,
                    record=records[position],
                )
    elif runnable:
        counter = occurrences if occurrences is not None else CallOccurrences()
        gate = asyncio.Semaphore(MAX_PARALLEL_TOOL_CALLS)

        async def _one(
            definition: ToolDefinition,
            call: ToolCall,
            run_arguments: dict[str, Any] | None,
            position: int,
            occurrence: int,
            _halt: Halt | None = None,
        ) -> tuple[str, bool]:
            async with gate:
                return await records[position].run(
                    partial(
                        run_prepared_call,
                        agent,
                        definition,
                        call,
                        run_id=run_id,
                        step=step_offset + position,
                        occurrence=occurrence,
                        run_arguments=run_arguments,
                        hook_context=context,
                    ),
                    idempotent=definition.idempotent,
                )

        # Occurrences are drawn here, in emission order, before any call runs.
        drawn_occurrences = [
            counter.next(call.name, call.arguments) for _, _, call, _ in runnable
        ]
        # A hard failure of one call cancels the others and waits for them.
        plain = list(zip(runnable, drawn_occurrences, strict=True))
        for group in overlap_groups(plain, lambda unit: unit[0][1]):
            results = await run_fanout(
                [
                    partial(
                        _one,
                        definition,
                        call,
                        run_arguments,
                        position,
                        occurrence,
                    )
                    for (position, definition, call, run_arguments), occurrence in group
                ]
            )
            for (unit, _), outcome in zip(group, results, strict=True):
                outcomes[unit[0]] = outcome

    return [outcome if outcome is not None else ("", True) for outcome in outcomes]


async def _checkpointed_unit(
    agent: Agent[Any],
    checkpoint: Any,
    definition: ToolDefinition,
    call: ToolCall,
    halt: Halt,
    **options: Any,
) -> tuple[str, bool]:
    """One call of an overlapped durable turn (the trailing ``halt`` is unused)."""
    return await _run_checkpointed(agent, checkpoint, definition, call, **options)


def _checkpoint_tenant(checkpoint: Any) -> str | None:
    """The tenant recorded on the checkpoint, for the ledger key.

    Preferred over the ambient tenant because a crash-recovery sweep may resume
    the run with none bound, and a key that moved with the ambient context
    would miss every row the original pass wrote.
    """
    recorded = getattr(getattr(checkpoint, "checkpoint", None), "tenant_id", None)
    return recorded if isinstance(recorded, str) and recorded else None


async def _run_checkpointed(
    agent: Agent[Any],
    checkpoint: Any,
    definition: ToolDefinition,
    call: ToolCall,
    *,
    run_id: str | None,
    step: int,
    tenant_id: str | None,
    run_arguments: dict[str, Any] | None = None,
    hook_context: dict[str, Any] | None = None,
    occurrence: int | None = None,
    gate: asyncio.Semaphore | None = None,
    record: ToolCallRecord | None = None,
) -> tuple[str, bool]:
    """Run one approved call as a checkpoint step, or replay its record.

    The step stores ``{"observation", "is_error"}`` — JSON, so the Postgres
    store round-trips it — and the ledger claim runs inside the step under the
    same occurrence, so the two layers agree on which call this is.

    ``occurrence`` is the one an overlapped turn drew up front; ``gate`` bounds
    how many calls *execute* at once (a replayed call holds no slot, and every
    step takes its replay cursor in emission order whatever it has to wait for).
    """
    audit = record or ToolCallRecord()
    arguments = dict(call.arguments or {})
    if occurrence is None:
        occurrence = checkpoint.next_occurrence(call.name, arguments)
    drawn = occurrence
    # Drawn on every pass, a replayed call included (see ``draw_call_scope``).
    call_scope = draw_call_scope(definition, checkpoint, call.name, arguments)

    async def _execute() -> dict[str, Any]:
        async with gate or contextlib.nullcontext():
            return await audit.run(_prepared, idempotent=definition.idempotent)

    async def _prepared() -> dict[str, Any]:
        with capture_reveals(agent) as revealed, bind_call_scope(call_scope):
            observation, is_error = await run_prepared_call(
                agent,
                definition,
                call,
                run_id=run_id,
                step=step,
                occurrence=drawn,
                tenant_id=tenant_id,
                run_arguments=run_arguments,
                hook_context=hook_context,
            )
        outcome: dict[str, Any] = {"observation": observation, "is_error": is_error}
        if revealed:
            # Kept with the call that revealed them, so a replay of this step
            # (which does not run the body) reveals them again.
            outcome["revealed"] = list(dict.fromkeys(revealed))
        return outcome

    # The key stays the model's arguments (a resumed run asks for the same
    # call again); what is stored is what the tool received, so a value a
    # pre-hook had masked is not kept in the step or the trajectory.
    stored = {} if run_arguments is None else {"persisted_args": dict(run_arguments)}
    recorded = await checkpoint.run_step(
        call.name,
        arguments,
        _execute,
        category=definition.category,
        occurrence=drawn,
        **stored,
    )
    failed = isinstance(recorded, dict) and bool(recorded.get("is_error"))
    # Still open when the step replayed: the tool did not run again.
    await audit.settle("failure" if failed else "success", replayed=True)
    if isinstance(recorded, dict):
        if recorded.get("revealed"):
            # A no-op for a live call (its body already did), a reveal for a
            # replayed one: the next turn is offered what the recorded run saw.
            agent.reveal_tools(recorded["revealed"])
        return str(recorded.get("observation", "")), failed
    return str(recorded), False
