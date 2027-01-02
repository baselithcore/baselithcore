"""The typed agent's tool loop, as an async generator of events.

:meth:`Agent.run` used to own this loop inline. It lives here so the same
loop can be *awaited* (``run``: wait for :class:`Completed`) or *observed*
(``run_events``: relay every event) without a second implementation that
could drift. Behaviour is unchanged: the loop still raises — only
``run_events`` turns an exception into a :class:`Failed` event.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import aclosing
from functools import partial
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from baselith.core.agent._ambient_checkpoint import inherited_checkpoint
from baselith.core.agent._durable_turns import durable_turn, turn_identity
from baselith.core.agent._nested import published_gate
from baselith.core.agent._repeat_guard import (
    AgentIterationLimitError,
    RepeatedToolCallError,
    RepeatGuard,
)
from baselith.core.agent._run_messages import TurnMessages
from baselith.core.agent._tool_dispatch import gate_context, system_prompt_for
from baselith.core.agent._tool_runtime import execute_tool_calls
from baselith.core.agent.events import (
    AgentEvent,
    Completed,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
)
from baselith.core.orchestration.call_keys import CallOccurrences
from baselith.core.reasoning.output_recall import output_store_for, recall_scope
from baselith.core.reasoning.overflow_recovery import SentHistory
from baselith.core.reasoning.react_types import loaded_tools, suggested_tools
from baselith.core.services.llm.deferred_tools import mark_suggested
from baselith.core.services.llm.messages import (
    Message,
    ToolResultBlock,
    message_from_result,
)
from baselith.core.services.llm.tool_calling import (
    LLMResult,
    LLMToolSpec,
    ResponseFormat,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.agent.agent import Agent
    from baselith.core.orchestration.checkpoint import CheckpointManager


def validate_history(history: Sequence[Message] | None) -> list[Message]:
    """Copy a caller's prior turns, refusing one a provider would reject.

    A history that ends on an assistant ``tool_use`` with no answering
    ``tool_result`` is an invalid conversation for every provider: appending a
    new user prompt after it fails at the API, far from the caller's bug.

    Args:
        history: Prior turns, oldest first, or ``None``.

    Returns:
        A new list (the caller's list is never mutated).

    Raises:
        ValueError: The last message has unanswered ``tool_use`` blocks.
    """
    turns = list(history or ())
    if turns and turns[-1].role == "assistant" and turns[-1].tool_uses:
        raise ValueError(
            "history ends with an assistant tool_use that has no tool_result; "
            "pass the history up to the last completed turn"
        )
    return turns


async def _turn_events(
    call: Callable[[Callable[[str], None] | None], Awaitable[LLMResult]],
) -> AsyncGenerator[str | LLMResult, None]:
    """One model turn as it happens: text chunks, then the whole result.

    The model call runs as a task that feeds a queue, because the provider
    delivers text through a callback while the loop is a generator: this is the
    bridge, and the only place the two meet. A turn on a provider that cannot
    stream simply yields the result with no chunks before it.

    ``call(on_text)`` makes the turn's model call. Under a checkpoint it is the
    recorded step (:mod:`baselith.core.agent._durable_turns`): a replayed turn
    never calls ``on_text``, so it yields its result with no chunks before it,
    like a provider that cannot stream.

    Whoever stops iterating (client disconnect, ``aclose``, cancellation) also
    stops the model call: the task is cancelled and awaited here, which closes
    the provider's stream and its HTTP connection before this generator ends.

    Yields:
        ``str`` chunks in arrival order, then exactly one :class:`LLMResult`.
        A failed call re-raises its exception after the chunks that preceded it.
    """
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    task = asyncio.ensure_future(call(queue.put_nowait))
    # FIFO behind every chunk: the sentinel can only follow the last one.
    task.add_done_callback(lambda _done: queue.put_nowait(None))
    try:
        while (chunk := await queue.get()) is not None:
            yield chunk
        yield await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.wait({task})
        if not task.cancelled():
            task.exception()  # mark retrieved: the consumer already left


def _turn_call(
    agent: Agent[Any],
    service: Any,
    messages: list[Message],
    *,
    sent: SentHistory,
    checkpoint: Any | None,
    turn: int,
    specs: list[LLMToolSpec] | None,
    response_format: ResponseFormat | None,
    system: str | None,
    on_live: Callable[[], None] | None = None,
) -> Callable[[Callable[[str], None] | None], Awaitable[LLMResult]]:
    """The model call for one turn: direct, or a recorded checkpoint step.

    ``messages`` is a snapshot of the conversation sent for this turn; under
    a checkpoint it is also what the step key digests. ``sent`` shortens what
    actually goes out once the provider said it was too long. ``on_live`` is
    called when the turn goes to the model, and not when it is replayed.
    """

    async def _generate(
        on_text: Callable[[str], None] | None,
    ) -> tuple[LLMResult, dict[str, Any]]:
        if on_live is not None:
            on_live()
        extra = {"on_text": on_text} if on_text is not None else {}
        return await sent.send(
            lambda fitting: agent._generate(
                service,
                fitting,
                specs=specs,
                response_format=response_format,
                system=system,
                **extra,
            ),
            messages,
        )

    if checkpoint is None:

        async def _direct(on_text: Callable[[str], None] | None) -> LLMResult:
            return (await _generate(on_text))[0]

        return _direct
    identity = turn_identity(
        turn,
        messages,
        model=agent.model,
        system=system,
        specs=specs,
        response_format=response_format,
    )

    def _durable(on_text: Callable[[str], None] | None) -> Awaitable[LLMResult]:
        return durable_turn(
            checkpoint,
            identity,
            lambda: _generate(on_text),
            message_from_result,
            lambda recorded: sent.replay(messages, recorded),
        )

    return _durable


def drive_run(
    agent: Agent[Any],
    prompt: str,
    *,
    history: Sequence[Message] | None,
    run_id: str | None,
    checkpoint: CheckpointManager | None,
    stream_text: bool = False,
) -> AsyncGenerator[AgentEvent, None]:
    """:func:`drive` under the run's hook identity: what ``Agent`` runs.

    A run with no ``run_id`` and no checkpoint, outside a host's
    :func:`~baselith.core.orchestration.hook_identity.hook_run_scope`, gets a
    generated run id (and the agent's ``name`` as agent id when nothing else
    names it) for its tool-hook events only, bound per step by
    :func:`~baselith.core.orchestration.hook_identity.identified_stream` so
    it never leaks into the consumer. The ledger and the checkpoint still see
    only ``run_id`` / ``checkpoint``.

    Inside a durable request, an agent given no ``checkpoint`` records under the
    request's (:mod:`baselith.core.agent._ambient_checkpoint`).
    """
    from baselith.core.orchestration.hook_identity import identified_stream

    if checkpoint is None:
        checkpoint = inherited_checkpoint(agent, prompt, history)
    events = drive(
        agent,
        prompt,
        history=history,
        run_id=run_id,
        checkpoint=checkpoint,
        stream_text=stream_text,
    )
    hook_run_id = run_id or getattr(checkpoint, "run_id", None)
    return identified_stream(agent, events, run_id=hook_run_id)


async def drive(
    agent: Agent[Any],
    prompt: str,
    *,
    history: Sequence[Message] | None,
    run_id: str | None,
    checkpoint: CheckpointManager | None,
    stream_text: bool = False,
) -> AsyncGenerator[AgentEvent, None]:
    """Run the tool loop, yielding events; the last one is :class:`Completed`.

    ``stream_text`` (set by ``run_events`` only) streams a plain-text turn's
    text as it is produced: one :class:`TextDelta` per provider chunk, instead
    of one per turn. ``run`` leaves it off — it never reads the deltas.

    Raises exactly what :meth:`Agent.run` documents (validation, iteration
    cap, budget, approval-pending). Never yields
    :class:`~baselith.core.agent.events.Failed`.
    """
    from baselith.core.agent.agent import AgentOutputValidationError, AgentResult
    from baselith.core.orchestration.enforcement import enforce_iteration

    turns = validate_history(history)
    service = agent._service()
    response_format = agent._response_format()
    system = system_prompt_for(agent.system_prompt, bool(agent._tools))
    context = gate_context(agent)
    # The run the calls belong to, for the tool hooks' events: the caller's
    # id, else the durable run's (never the per-scope ledger id below).
    hook_run_id = run_id or getattr(checkpoint, "run_id", None)
    if hook_run_id:
        context["run_id"] = hook_run_id

    if checkpoint is not None and not run_id:
        # A child scope (a crew task, a workflow node) has its own ledger id:
        # its occurrences restart per scope, so sharing the run id would let
        # two scopes' identical calls collide in the ledger.
        run_id = getattr(checkpoint, "ledger_run_id", None) or checkpoint.run_id
    occurrences = CallOccurrences()
    repeats = (
        RepeatGuard(agent.max_identical_calls)
        if agent.max_identical_calls is not None
        else None
    )
    messages: list[Message] = [*turns, Message.user(prompt)]
    sent = SentHistory(protect=frozenset({len(turns)}))
    outputs = output_store_for(agent._tools)
    tool_calls_made: list[str] = []
    retries_left = agent.max_retries
    last_error: Exception | None = None
    plain_text = agent.output_type is None
    suggested = await suggested_tools(agent._tools, prompt)
    # What the run's user adds while it works, read between turns.
    inbox = TurnMessages(checkpoint)
    # The tool definitions, rebuilt only when the set the model is shown
    # changes: inferring every tool's schema again on each round trip was the
    # largest share of the loop's own CPU on a large tool set.
    shown: tuple[frozenset[str], tuple[int, ...]] | None = None
    base_specs: list[LLMToolSpec] | None = None

    for iteration in range(1, agent.max_iterations + 1):
        # Charges the ambient request budget for this round trip (a no-op
        # outside an orchestrated request); raises when the cap is hit.
        # A replayed turn ticks it too: the resumed pass walks the same loop.
        enforce_iteration(context)
        # Per round trip: a tool may reveal deferred tools for the next call.
        showing = (frozenset(agent._deferred), tuple(map(id, agent._tools.values())))
        if showing != shown:
            shown, base_specs = showing, agent._tool_specs()
        specs = mark_suggested(base_specs, suggested)
        identity = partial(
            turn_identity,
            model=agent.model,
            system=system,
            specs=specs,
            response_format=response_format,
        )
        messages = inbox.read(iteration - 1, messages, identity)
        streamed = False
        result: LLMResult | None = None
        model_call = _turn_call(
            agent,
            service,
            list(messages),
            sent=sent,
            checkpoint=checkpoint,
            turn=iteration - 1,
            specs=specs,
            response_format=response_format,
            system=system,
            on_live=inbox.went_live,
        )
        if stream_text and plain_text:
            async with aclosing(_turn_events(model_call)) as turn:
                async for item in turn:
                    if isinstance(item, str):
                        streamed = True
                        yield TextDelta(text=item)
                    else:
                        result = item
            assert result is not None
        else:
            result = await model_call(None)
        # Verbatim, before anything else: the API requires the turn that
        # requested the tools — thinking blocks included — to come back
        # unchanged alongside their results.
        messages.append(message_from_result(result))
        # A turn that did not stream (provider without streaming, kill switch
        # off, a degraded path) still owes its text, once and whole.
        if plain_text and result.text and not streamed:
            yield TextDelta(text=result.text)

        if result.tool_calls:
            calls = list(result.tool_calls)
            for call in calls:
                yield ToolCallStarted(
                    call_id=call.id,
                    name=call.name,
                    arguments=dict(call.arguments or {}),
                )
            # Gated in order, then run: calls that cannot disturb each other
            # overlap. Each call's occurrence in the run keeps a loop
            # that legitimately calls one tool twice with identical
            # arguments from collapsing into one ledger entry.
            refused: dict[int, tuple[str, bool]] = {}
            if repeats is not None:
                try:
                    for position, call in enumerate(calls):
                        if (note := repeats.check(call)) is not None:
                            refused[position] = (note, True)
                except RepeatedToolCallError as stop:
                    stop.tool_calls_made = list(tool_calls_made)
                    raise
            runnable = [c for i, c in enumerate(calls) if i not in refused]
            # No yield inside: a ``ContextVar`` set here cannot leak into the
            # consumer between events.
            with published_gate(agent, context), recall_scope(outputs):
                executed = await execute_tool_calls(
                    agent,
                    runnable,
                    context=context,
                    run_id=run_id,
                    step_offset=len(tool_calls_made),
                    occurrences=occurrences,
                    checkpoint=checkpoint,
                )
            ran = iter(executed)
            outcomes = [
                refused[i] if i in refused else next(ran) for i in range(len(calls))
            ]
            results: list[ToolResultBlock] = []
            for call, (observation, is_error) in zip(calls, outcomes, strict=True):
                tool_calls_made.append(call.name)
                results.append(
                    ToolResultBlock(
                        tool_use_id=call.id,
                        content=observation,
                        is_error=is_error,
                        loaded_tools=loaded_tools(agent._tools, call, observation),
                    )
                )
                yield ToolCallFinished(
                    call_id=call.id,
                    name=call.name,
                    content=observation,
                    is_error=is_error,
                )
            # One message for the whole turn: a provider rejects a
            # conversation whose parallel tool calls are answered apart.
            messages.append(Message.tool_results(results))
            continue

        text = result.text or ""
        # An answer is not final while the user has said something it does not
        # know about: the next turn reads it, if there is a turn left.
        reopened = inbox.outstanding(
            iteration,
            messages,
            identity,
            turns_left=agent.max_iterations - iteration,
            budget=context.get("loop_budget"),
        )
        if plain_text:
            if reopened:
                continue
            yield Completed(
                result=sent.cuts.onto(
                    AgentResult(
                        output=text,
                        text=text,
                        tool_calls_made=tool_calls_made,
                        iterations=iteration,
                        messages=messages,
                    )
                )
            )
            return
        try:
            parsed = agent._parse_output(text)
        except (ValidationError, ValueError) as exc:
            last_error = exc
            if retries_left <= 0:
                assert agent.output_type is not None
                raise AgentOutputValidationError(
                    f"output failed {agent.output_type.__name__} validation "
                    f"after {agent.max_retries} retries: {exc}",
                    last_error=exc,
                ) from exc
            retries_left -= 1
            # A correction turn, not a rewritten prompt: the failed answer
            # is already in the history as the assistant turn above.
            messages.append(
                Message.user(
                    f"That failed validation against the required schema: "
                    f"{exc}\nReply again with ONLY a JSON object matching "
                    f"the schema."
                )
            )
            continue
        if reopened:
            continue
        yield Completed(
            result=sent.cuts.onto(
                AgentResult(
                    output=parsed,
                    text=text,
                    tool_calls_made=tool_calls_made,
                    iterations=iteration,
                    messages=messages,
                )
            )
        )
        return

    raise AgentIterationLimitError(
        f"Agent.run exceeded max_iterations={agent.max_iterations} "
        f"(last validation error: {last_error})",
        tool_calls_made=tool_calls_made,
    )


__all__ = ["drive", "validate_history"]
