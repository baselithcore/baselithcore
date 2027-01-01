"""Guarded tool execution for the ReAct loop.

Holds everything between "the model asked for a tool" and "here is the
observation": the enforcement chokepoint, argument validation, the idempotency
ledger, the timeout and retry policy, and the consecutive-failure circuit
breaker. The pieces that surround the call itself live in
:mod:`baselith.core.reasoning.react_tool_gate`, and the checkpoint/ledger wrapper that
decides between executing and replaying in :mod:`baselith.core.reasoning.react_ledger`
(module size cap).

Mixed into :class:`baselith.core.reasoning.react.ReActAgent`; not useful standalone.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.durable_fanout import (
    concurrent_steps_allowed,
    run_durable_fanout,
)
from baselith.core.orchestration.tool_effects import (
    OUTCOME_UNKNOWN_NOTE,
    EffectState,
    effect_of_result,
)
from baselith.core.orchestration.tool_output import escape_untrusted_markers
from baselith.core.reasoning.react_failure import (
    ToolObservation,
    control_flow_errors,
    failure_observation,
    lost_answer,
)
from baselith.core.reasoning.react_ledger import ToolLedgerMixin, observation_is_error
from baselith.core.reasoning.react_tool_gate import (
    ArgumentRewrite,
    build_gate_context,
    dispatch_post_hook,
    gate_denial,
    invalid_arguments_message,
    note_tool_outcome,
    render_observation,
    shape_denial,
)
from baselith.core.reasoning.react_types import ToolDefinition
from baselith.core.reasoning.tool_ordering import overlap_groups
from baselith.core.utils.concurrency import run_tool_call
from baselith.core.utils.fanout import Halt, run_fanout

logger = get_logger(__name__)

#: Ceiling on tool calls executed concurrently within one multi-tool turn.
#: Models emit a handful per turn; the bound is there so a pathological fan-out
#: cannot open an unbounded number of sockets or thread-pool slots at once.
MAX_PARALLEL_TOOL_CALLS = 8


def _unknown_tool_message(name: str, tools: dict[str, ToolDefinition]) -> str:
    """Runtime narration for a tool the model invented.

    ``name`` is whatever the model wrote, so it is tool-adjacent content being
    interpolated into a string that lands outside the untrusted envelope; its
    markers are neutralised. The registered names are the operator's own and
    need no scrubbing.
    """
    return (
        f"Error: unknown tool '{escape_untrusted_markers(name)}'. "
        f"Available tools: {list(tools)}"
    )


async def _run_unit(
    run: Callable[[ToolDefinition, dict[str, Any], dict[str, Any]], Awaitable[str]],
    tool: ToolDefinition,
    kwargs: dict[str, Any],
    run_kwargs: dict[str, Any],
    _halt: Halt,
) -> str:
    """Adapt one call of a plain overlapped turn to a fan-out unit."""
    return await run(tool, kwargs, run_kwargs)


class ToolExecutionMixin(ToolLedgerMixin):
    """Tool dispatch, gating and failure accounting for :class:`ReActAgent`.

    Expects the host class to provide ``_tools``, ``_tool_timeout``,
    ``_tool_retries``, ``_retry_backoff``, ``_autonomy_policy``,
    ``_human_intervention``, ``_contract_validator``, ``_loop_budget``,
    ``_checkpoint``, ``_max_consecutive_tool_failures``, ``_failure_streak``
    and ``_stall_guard``.

    Three attributes are optional and lazily defaulted here, so a host that
    predates them keeps working: ``_tool_hooks`` (a per-agent
    :class:`~baselith.core.orchestration.hooks.ToolHookRegistry`; the process-wide one
    is used when unset), ``_tool_ledger`` (a
    :class:`~baselith.core.orchestration.idempotency.ToolLedger`; an in-process one is
    created on first effectful call) and ``_ledger_run_id``.
    """

    _tools: dict[str, ToolDefinition]
    _tool_timeout: float | None
    _tool_retries: int
    _retry_backoff: float
    _autonomy_policy: Any | None
    _human_intervention: Any | None
    _contract_validator: Any | None
    _loop_budget: Any | None
    _checkpoint: Any | None
    _max_consecutive_tool_failures: int | None
    _failure_streak: int
    _stall_guard: Any | None
    #: Stable identifier of this agent for the tool-hook events; a host sets
    #: it (the orchestrator, from its context). Unset, the contract's declared
    #: name is used, else nothing.
    agent_id: str | None = None

    async def _execute_tool(self, name: str, args_raw: str) -> str:
        """Execute a text-parsed tool call (positional args from raw string)."""
        args = [a.strip().strip("\"'") for a in args_raw.split(",") if a.strip()]
        return await self._run_tool_guarded(name, tuple(args), {})

    async def _execute_tool_call(self, name: str, arguments: dict[str, Any]) -> str:
        """Execute a structured (native) tool call with keyword arguments.

        The arguments came from the model, so they are schema-checked before
        anything is gated or dispatched.
        """
        return await self._run_tool_guarded(
            name, (), dict(arguments), validate_schema=True
        )

    async def _execute_tool_calls(
        self, calls: list[tuple[str, dict[str, Any]]]
    ) -> list[str]:
        """Run one turn's ``(name, arguments)`` calls, observations in order.

        A native multi-tool turn emits every call before seeing any result.
        Calls that cannot disturb each other overlap, so the turn pays the
        slowest and not the sum; a call with effects keeps its place in the
        order (:mod:`baselith.core.reasoning.tool_ordering`).

        The **gates** still run sequentially, ahead of any execution: approval
        and budget refusals are fail-closed and abort the turn, so a tool later
        in the turn must not already have run when an earlier one is denied.
        Only the approved invocations overlap, bounded so a wide fan-out cannot
        swamp the tool backends.
        """
        if not calls:
            return []

        observations: list[str | None] = [None] * len(calls)
        # (index, tool, model kwargs, kwargs to run with): the model's kwargs
        # key the ledger and the checkpoint, the run kwargs reach the tool.
        runnable: list[tuple[int, ToolDefinition, dict[str, Any], dict[str, Any]]] = []

        for index, (name, arguments) in enumerate(calls):
            tool = self._tools.get(name)
            if tool is None:
                observations[index] = _unknown_tool_message(name, self._tools)
                continue
            kwargs = dict(arguments)
            # Reject malformed arguments before the gate: a call the model got
            # wrong must not consume an approval or a budget entry.
            invalid = invalid_arguments_message(tool, kwargs)
            if invalid is not None:
                observations[index] = invalid
                continue
            # Propagates ApprovalPendingError / BudgetExceededError, which must
            # abort the turn before any later tool in it executes.
            gated = await self._enforce_tool_gates(tool, args=kwargs)
            if isinstance(gated, str):
                observations[index] = gated
                continue
            run_kwargs = kwargs
            if isinstance(gated, ArgumentRewrite):
                if not isinstance(gated.args, dict):
                    observations[index] = shape_denial(tool.name)
                    continue
                run_kwargs = gated.args
            runnable.append((index, tool, kwargs, run_kwargs))

        if runnable:
            if self._checkpoint is not None and (
                len(runnable) > 1 and concurrent_steps_allowed(self._checkpoint)
            ):
                # ORCHESTRATOR_DURABLE_PARALLEL: overlap the turn's calls like
                # the non-durable branch below. Steps are keyed by tool,
                # arguments and occurrence (not by when they ran) and the store
                # serialises step saves, so replay is unchanged; occurrences are
                # drawn here, in emission order, before any call runs.
                gate = asyncio.Semaphore(MAX_PARALLEL_TOOL_CALLS)
                drawn = [
                    self._draw_step_occurrence(tool, (), kwargs)
                    for _, tool, kwargs, _ in runnable
                ]
                units = list(zip(runnable, drawn, strict=True))
                for group in overlap_groups(units, lambda unit: unit[0][1]):
                    overlapped = await run_durable_fanout(
                        self._checkpoint,
                        [
                            partial(self._invoke_durable_unit, *call[1:], drawn_, gate)
                            for call, drawn_ in group
                        ],
                    )
                    for (call, _), observation in zip(group, overlapped, strict=True):
                        observations[call[0]] = observation
            elif self._checkpoint is not None:
                # Durable mode runs the turn sequentially by default: the
                # checkpoint's replay cursor must assign the same key to the
                # same call on every pass, and concurrent per-step saves would
                # interleave version bumps in the store. Correctness of resume
                # beats intra-turn latency here.
                for index, tool, kwargs, run_kwargs in runnable:
                    observations[index] = await self._invoke_tool(
                        tool, (), kwargs, run_kwargs=run_kwargs
                    )
            else:
                gate = asyncio.Semaphore(MAX_PARALLEL_TOOL_CALLS)

                async def _run(
                    tool: ToolDefinition,
                    kwargs: dict[str, Any],
                    run_kwargs: dict[str, Any],
                ) -> str:
                    async with gate:
                        return await self._invoke_tool(
                            tool, (), kwargs, run_kwargs=run_kwargs
                        )

                # A hard failure of one call cancels the others and waits for them.
                for calls_ in overlap_groups(runnable, lambda call: call[1]):
                    results = await run_fanout(
                        [
                            partial(_run_unit, _run, tool, kw, run_kw)
                            for _, tool, kw, run_kw in calls_
                        ]
                    )
                    for (index, *_), observation in zip(calls_, results, strict=True):
                        observations[index] = observation

        return [o if o is not None else "" for o in observations]

    async def _invoke_durable_unit(
        self,
        tool: ToolDefinition,
        kwargs: dict[str, Any],
        run_kwargs: dict[str, Any],
        occurrence: int | None,
        gate: asyncio.Semaphore,
        _halt: Halt,
    ) -> str:
        """One call of an overlapped durable turn (``_halt`` is unused)."""
        return await self._invoke_tool(
            tool, (), kwargs, run_kwargs=run_kwargs, occurrence=occurrence, gate=gate
        )

    def _effective_tool_timeout(self) -> float | None:
        """Per-call timeout: the configured cap, shrunk to the ambient
        LoopBudget's remaining wall-clock so one tool can't outlive the
        request deadline. Falls back to the static cap outside an
        orchestrated request."""
        try:
            from baselith.core.orchestration.budget_context import get_active_budget

            budget = get_active_budget()
            remaining = budget.remaining_seconds() if budget is not None else None
        except Exception:
            logger.debug("Ambient LoopBudget unreadable; static timeout", exc_info=True)
            remaining = None
        if remaining is None:
            return self._tool_timeout
        if self._tool_timeout is None:
            return max(remaining, 0.001)
        return max(min(self._tool_timeout, remaining), 0.001)

    def _active_budget(self) -> Any | None:
        """Explicit LoopBudget when injected, else the ambient request budget."""
        if self._loop_budget is not None:
            return self._loop_budget
        try:
            from baselith.core.orchestration.budget_context import get_active_budget

            return get_active_budget()
        except Exception:
            logger.debug("Ambient LoopBudget unreadable", exc_info=True)
            return None

    async def _enforce_tool_gates(
        self, tool: ToolDefinition, args: Any | None = None
    ) -> str | ArgumentRewrite | None:
        """Push one invocation through the single enforcement chokepoint.

        Delegates to :func:`baselith.core.orchestration.enforcement.enforce_tool_invocation`
        rather than re-checking contract / autonomy / budget by hand. That is
        the whole point: every control the chokepoint gains — plugin capability
        checks, the tool rate limit, veto-capable pre-hooks, the audit trail —
        now applies to the ReAct loop too, instead of only to orchestrated
        handlers.

        Args:
            tool: The tool about to run.
            args: Its arguments, hashed (never stored raw) into the audit
                record and the pre-hook event.

        Returns:
            An error-observation string when the call is denied — the loop
            continues and the model can adapt —, an :class:`ArgumentRewrite`
            when it may proceed with arguments a pre-hook had redacted, or
            None when it may proceed as asked.

        Raises:
            ApprovalPendingError: Durable human-in-the-loop pause.
            BudgetExceededError: A per-request cap was hit (fail-closed).
        """
        from baselith.core.orchestration.autonomy import ApprovalPendingError
        from baselith.core.orchestration.enforcement import enforce_tool_invocation
        from baselith.core.orchestration.limits import BudgetExceededError

        try:
            rewritten = await enforce_tool_invocation(
                build_gate_context(self),
                tool.name,
                tool.normalized_category(),
                args=args,
                accepts_rewrite=True,
            )
        except (ApprovalPendingError, BudgetExceededError):
            # Fail-closed by design: the run pauses durably, or aborts.
            raise
        except Exception as exc:
            return gate_denial(tool.name, exc)
        return ArgumentRewrite(rewritten) if rewritten is not None else None

    def _note_tool_outcome(self, observation: str) -> str | None:
        """Track the consecutive-failure streak; return an escalation message
        when the configured cap is crossed, else None.

        Body in :func:`baselith.core.reasoning.react_tool_gate.note_tool_outcome`
        (extracted for the module size cap).
        """
        return note_tool_outcome(self, observation)

    async def _run_tool_guarded(
        self,
        name: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        *,
        validate_schema: bool = False,
    ) -> str:
        """Look the tool up, validate, gate it, then run it.

        Args:
            name: Tool name as the model spelled it.
            args: Positional arguments (legacy text-parsed loop only).
            kwargs: Keyword arguments.
            validate_schema: Check ``kwargs`` against the tool's JSON Schema
                first. On for structured calls, where the model authored a
                typed object; off for the text loop, whose comma-split strings
                are positional and describe nothing a schema can judge.
        """
        tool = self._tools.get(name)
        if tool is None:
            return _unknown_tool_message(name, self._tools)

        if validate_schema:
            invalid = invalid_arguments_message(tool, kwargs)
            if invalid is not None:
                return invalid

        gated = await self._enforce_tool_gates(tool, args=kwargs or list(args))
        if isinstance(gated, str):
            return gated
        if isinstance(gated, ArgumentRewrite):
            # The gate saw ``kwargs`` when there were any, else the positional
            # list, and hands back the same shape redacted.
            if kwargs and isinstance(gated.args, dict):
                return await self._invoke_tool(
                    tool, args, kwargs, run_kwargs=gated.args
                )
            if not kwargs and isinstance(gated.args, list):
                return await self._invoke_tool(
                    tool, args, kwargs, run_args=tuple(gated.args)
                )
            # Never fall back to the unredacted arguments.
            return shape_denial(tool.name)
        return await self._invoke_tool(tool, args, kwargs)

    async def _invoke_tool_uncheckpointed(
        self, tool: ToolDefinition, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> str:
        """Run an already-gated tool, applying timeout, retries and rendering.

        Only a call that may be repeated is retried (``read_only``, or declared
        ``idempotent``): a connection that broke after the request went out looks
        the same as one that broke before, and retrying sent the mail twice.

        Split from :meth:`_run_tool_guarded` so a multi-tool turn can gate its
        calls in order and then overlap only the invocations.
        """
        name = tool.name
        # This method's error strings are runtime narration and therefore live
        # OUTSIDE the untrusted envelope. ``safe_name`` is what keeps that
        # trusted region trusted; what the tool said about its own failure is
        # bounded, scanned and sealed by ``_failure_observation``.
        safe_name = escape_untrusted_markers(name)
        started = time.perf_counter()
        retries = self._tool_retries if tool.may_repeat else 0

        async def _invoke() -> Any:
            if inspect.iscoroutinefunction(tool.fn):
                coro = tool.fn(*args, **kwargs)
            else:
                coro = run_tool_call(tool.fn, *args, **kwargs)
            timeout = self._effective_tool_timeout()
            # `asyncio.timeout(None)` is a no-op deadline: one path, not two.
            async with asyncio.timeout(timeout):
                return await coro

        async def _finish(
            observation: str, ok: bool, effect: EffectState, raw: Any = None
        ) -> str:
            await dispatch_post_hook(
                self,
                tool,
                ok=ok,
                elapsed_ms=(time.perf_counter() - started) * 1000,
                args=kwargs or list(args),
                result=observation if raw is None else raw,
            )
            return ToolObservation(observation, effect)

        async def _failed(observation: str, exc: BaseException) -> str:
            if not lost_answer(tool, exc):
                return await _finish(observation, False, "failed")
            return await _finish(
                f"{observation}\n{OUTCOME_UNKNOWN_NOTE}", False, "unknown"
            )

        for attempt in range(retries + 1):
            try:
                result = await _invoke()
                # SkillResult is unpacked (snapshot to the model, success to
                # the failure streak); everything else is bounded, scanned and
                # sealed in the untrusted envelope.
                observation, ok = render_observation(name, result)
                # Hooks read the tool's own value, not the envelope around it.
                return await _finish(
                    observation, ok, effect_of_result(result, ok), result
                )
            except control_flow_errors():
                # Run control, not a tool failure. First on purpose:
                # ``ApprovalPendingError`` is an ``OSError`` and would be retried.
                raise
            except TimeoutError as exc:
                # Also reachable via a tool's own socket timeout (builtin
                # TimeoutError subclasses OSError, so this clause must come
                # first) — hence the None-safe wording.
                after = (
                    f" after {self._tool_timeout:.1f}s"
                    if self._tool_timeout is not None
                    else ""
                )
                logger.warning("Tool '%s' timed out%s", name, after)
                return await _failed(
                    f"Error executing '{safe_name}': timed out{after}", exc
                )
            except (ConnectionError, OSError) as exc:
                if attempt < retries:
                    delay = self._retry_backoff * (2**attempt)
                    logger.warning(
                        "Tool '%s' transient failure (%s), retry %d/%d in %.1fs",
                        name,
                        type(exc).__name__,
                        attempt + 1,
                        retries,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                logger.warning("Tool '%s' raised %s: %s", name, type(exc).__name__, exc)
                return await _failed(failure_observation(name, exc), exc)
            except Exception as exc:
                logger.warning("Tool '%s' raised %s: %s", name, type(exc).__name__, exc)
                return await _failed(failure_observation(name, exc), exc)
        # Unreachable: every path in the loop returns.
        return f"Error executing '{safe_name}': exhausted retries"


__all__ = ["ToolExecutionMixin", "observation_is_error"]
