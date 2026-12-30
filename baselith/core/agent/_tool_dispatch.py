"""Everything the typed :class:`~baselith.core.agent.agent.Agent` does around a tool
call, except running it.

The loop used to splat model-written arguments straight into a callable and
stringify whatever came back. Four things were missing, and each one is here:

1. **Argument validation** — a hallucinated key or a string where an int
   belongs became an opaque ``TypeError`` *after* the call had consumed a
   budget entry. Validated against the tool's own JSON Schema, it becomes a
   message the model can correct on its next turn.
2. **Gating** — every dispatch goes through
   :func:`baselith.core.orchestration.enforcement.enforce_tool_invocation`, the single
   chokepoint that owns the contract check, the plugin-capability check, the
   approval gate, the tool-call budget, the rate limiter, the pre-hooks and the
   audit trail. The loop enforced none of them.
3. **Rendering** — a :class:`~baselith.core.plugins.result.SkillResult` becomes its
   ``snapshot`` (not a Pydantic repr) and its ``success`` decides ``is_error``;
   every tool-controlled string is bounded, scanned and sealed in the untrusted
   envelope. This is the *single* seam where that happens: ``wrap_untrusted``
   is deliberately not idempotent, so nothing downstream may re-wrap.
4. **Idempotency** — the ledger claim that keeps an effectful call from
   running twice across a retry of the same ``run_id``. The key is the call's
   content plus its occurrence in the run
   (:mod:`baselith.core.orchestration.call_keys`), not its position, so a retry whose
   model takes a different path still replays what already happened.

Split from ``agent.py`` for the file-size cap.
"""

from __future__ import annotations

import dataclasses
import json
import time
from typing import TYPE_CHECKING, Any

from baselith.core.agent._safety import (
    ambient_gate_for,
    destructive_denial,
    note_undeclared_category,
)
from baselith.core.agent._tool_ledger import (
    EMPTY_RESULT_NOTE as _EMPTY_RESULT_NOTE,
)
from baselith.core.agent._tool_ledger import ledger_keys as _ledger_keys
from baselith.core.agent._tool_ledger import replayed as _replayed
from baselith.core.agent._tool_specs import build_tool_specs, system_prompt_for
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.idempotency import (
    claim_call,
)
from baselith.core.orchestration.tool_output import escape_untrusted_markers
from baselith.core.reasoning.react_failure import (
    control_flow_errors,
    failure_fragment,
    release_claim,
)
from baselith.core.reasoning.react_tool_gate import (
    dispatch_post_hook,
    gate_denial,
    invalid_arguments_message,
    render_observation,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.agent.agent import Agent
    from baselith.core.reasoning.react import ToolDefinition
    from baselith.core.services.llm.tool_calling import ToolCall

logger = get_logger(__name__)

__all__ = [
    "build_tool_specs",
    "execute_tool",
    "gate_context",
    "gate_tool_call",
    "prepare_tool_call",
    "run_prepared_call",
    "system_prompt_for",
]


def _ambient_tenant() -> str | None:
    """The current tenant, or None when unset/unavailable.

    Strict tenant isolation raises when nothing is bound, and an ``Agent.run``
    outside a request (CLI, eval harness, background job) is a normal case; the
    tenant only scopes the rate limiter and the audit record.
    """
    try:
        from baselith.core.context import get_current_tenant_id

        return get_current_tenant_id()
    except Exception:  # silent-ok: an unbound tenant is a normal CLI/eval case
        return None


def gate_context(agent: Agent) -> dict[str, Any]:
    """Assemble the orchestration context the enforcement chokepoint reads.

    Each control there is a no-op when its key is absent, so an agent running
    outside an orchestrated request still passes through the shared
    plugin-capability check, rate limiter, pre-hooks and audit trail — which is
    why ``tenant_id`` is always present even when it is ``None``: the
    chokepoint short-circuits on an empty context.

    The budget is picked up *ambiently*, and so are the request's approval
    controls: ``Orchestrator.process`` publishes its autonomy policy, approval
    channel and checkpoint (:func:`~baselith.core.orchestration.budget_context.activate_request_gate`),
    and an agent left at the default takes them (:func:`ambient_gate_for`), so
    one a plugin handler builds inside a request is gated by the policy the
    request runs under. An agent with its own policy (or an explicit ``None``)
    keeps it, and a host can still inject ``agent._autonomy_policy`` (and
    optionally ``_human_intervention`` / ``_checkpoint``) the way
    ``_tool_hooks`` is injected. Outside any request there is nothing ambient,
    and the approval gate is **inert unless a host injects a policy**:
    manufacturing a default ``AutonomyPolicy()`` there would start demanding
    approval for every effectful tool of every standalone typed agent, with no
    channel to approve on — a fail-closed break, not a fix.

    The request's tool contract is inherited whatever policy the agent carries,
    or a nested agent would be a way around the list of tools the request may
    call. An agent with a contract of its own answers to that one.
    """
    from baselith.core.orchestration.budget_context import (
        get_active_budget,
        get_request_gate,
    )

    context: dict[str, Any] = {"tenant_id": _ambient_tenant()}
    budget = get_active_budget()
    if budget is not None:
        context["loop_budget"] = budget
    for attribute, key in (
        ("_autonomy_policy", "autonomy_policy"),
        ("_human_intervention", "human_intervention"),
        ("_checkpoint", "checkpoint"),
        ("_contract_validator", "contract_validator"),
        ("_tool_hooks", "tool_hooks"),
    ):
        value = getattr(agent, attribute, None)
        if value is not None:
            context[key] = value
    gate = ambient_gate_for(agent)
    if gate is not None:
        # The request's own controls fill only what the agent does not carry.
        for key, value in (
            ("autonomy_policy", gate.autonomy_policy),
            ("human_intervention", gate.human_intervention),
            ("checkpoint", gate.checkpoint),
        ):
            if value is not None and key not in context:
                context[key] = value
    request = get_request_gate()
    if request is not None and request.contract_validator is not None:
        context.setdefault("contract_validator", request.contract_validator)
    # Who is calling, for the hook events (an explicit ``agent_id`` attribute,
    # else the contract's declared name). The run id is added by the loop,
    # which knows the run-level id.
    from baselith.core.orchestration.hook_identity import agent_id_of

    agent_id = agent_id_of(agent)
    if agent_id is not None:
        context["agent_id"] = agent_id
    return context


def _renderable(value: Any) -> Any:
    """Normalise a tool's return value for the observation renderer.

    Strings and ``SkillResult``s are handed over untouched (the renderer
    unpacks the latter); anything else is JSON-encoded, which is what the model
    can actually read — ``str(dict)`` is a Python repr.
    """
    from baselith.core.plugins.result import SkillResult

    if isinstance(value, str | SkillResult):
        return value
    return json.dumps(value, default=str)


def _runtime_error(message: str) -> tuple[str, bool]:
    """A runtime-authored failure observation (never envelope-wrapped).

    The loop's own narration stays outside the untrusted envelope — teaching
    the model to distrust the runtime would be teaching it to distrust itself —
    so any fragment the tool or the model controls is scrubbed of envelope
    markers before it is interpolated.
    """
    return message, True


async def _gate(
    definition: ToolDefinition,
    call: ToolCall,
    context: dict[str, Any],
    *,
    accepts_rewrite: bool = True,
) -> str | dict[str, Any] | None:
    """Push the call through the enforcement chokepoint.

    Returns:
        A denial observation, the redacted arguments to run with (only with
        ``accepts_rewrite``; without it a redaction denies), or None when the
        call may proceed as asked.

    Raises:
        ApprovalPendingError: A durable human-in-the-loop pause.
        BudgetExceededError: A per-request cap was hit (fail-closed).
    """
    from baselith.core.orchestration.autonomy import ApprovalPendingError
    from baselith.core.orchestration.enforcement import enforce_tool_invocation
    from baselith.core.orchestration.limits import BudgetExceededError

    try:
        rewritten = await enforce_tool_invocation(
            context,
            definition.name,
            definition.normalized_category(),
            args=call.arguments or {},
            accepts_rewrite=accepts_rewrite,
        )
    except (ApprovalPendingError, BudgetExceededError):
        raise
    except Exception as exc:
        return gate_denial(definition.name, exc)
    if rewritten is None:
        return None
    if not isinstance(rewritten, dict):
        # Never fall back to the unredacted arguments.
        return gate_denial(
            definition.name, PermissionError("redacted arguments are not a mapping")
        )
    return rewritten


async def execute_tool(
    agent: Agent,
    call: ToolCall,
    *,
    context: dict[str, Any],
    run_id: str | None = None,
    step: int = 0,
    occurrence: int = 0,
) -> tuple[str, bool]:
    """Validate, gate, run and render one tool call.

    Args:
        agent: The owning agent (tools, ledger, hooks).
        call: What the model asked for.
        context: The gate context from :func:`gate_context`.
        run_id: Identifier shared by every attempt at this run; without one the
            idempotency ledger has nothing to deduplicate against.
        step: Position of the call within the run; names only the legacy
            positional ledger key, for rows written before the switch.
        occurrence: How many identical calls this run already requested, so a
            loop that legitimately calls one tool twice with identical
            arguments is not collapsed into a single ledger entry. A caller
            issuing several calls draws it from a
            :class:`~baselith.core.orchestration.call_keys.CallOccurrences`.

    Returns:
        tuple[str, bool]: ``(observation, is_error)`` — the text the model
        reads and whether it describes a failure. ``is_error`` rides back on
        the ``tool_result`` block; a failure the model cannot see is a failure
        it will not correct.

    Raises:
        ApprovalPendingError: A durable human-in-the-loop pause.
        BudgetExceededError: A per-request cap was hit (fail-closed).
    """
    definition, early, run_call = await gate_tool_call(agent, call, context)
    if definition is None:
        assert early is not None
        return early
    return await run_prepared_call(
        agent,
        definition,
        call,
        run_id=run_id,
        step=step,
        occurrence=occurrence,
        run_arguments=run_call.arguments if run_call is not call else None,
        hook_context=context,
    )


async def prepare_tool_call(
    agent: Agent, call: ToolCall, context: dict[str, Any]
) -> tuple[ToolDefinition | None, tuple[str, bool] | None]:
    """Resolve and gate one call without running it, as asked.

    The caller runs ``call`` itself, so it cannot apply redacted arguments: a
    pre-hook that requires a redaction denies the call here. Callers that can
    apply them use :func:`gate_tool_call`.

    Returns:
        ``(definition, None)`` when the call may run, or ``(None, outcome)``
        with the observation to return in its place.

    Raises:
        ApprovalPendingError: A durable human-in-the-loop pause.
        BudgetExceededError: A per-request cap was hit (fail-closed).
    """
    definition, early, _ = await _prepare(agent, call, context, accepts_rewrite=False)
    return definition, early


async def gate_tool_call(
    agent: Agent, call: ToolCall, context: dict[str, Any]
) -> tuple[ToolDefinition | None, tuple[str, bool] | None, ToolCall]:
    """Resolve and gate one call; also return the call to actually run.

    Separated from the execution half so a multi-tool turn can gate its calls
    strictly in order and then overlap only the approved invocations. Gate
    order is load-bearing: approval and budget refusals are fail-closed and
    abort the turn, so a tool later in the turn must not already be running
    when an earlier one is denied.

    Args:
        agent: The owning agent.
        call: What the model asked for.
        context: The gate context from :func:`gate_context`.

    Returns:
        ``(definition, None, run_call)`` when the call may run, or
        ``(None, outcome, call)`` with the observation to return in its place.
        ``run_call`` is ``call`` itself, or a copy carrying the arguments a
        pre-hook had redacted; ledger and checkpoint keys keep using ``call``.

    Raises:
        ApprovalPendingError: A durable human-in-the-loop pause.
        BudgetExceededError: A per-request cap was hit (fail-closed).
    """
    return await _prepare(agent, call, context, accepts_rewrite=True)


async def _prepare(
    agent: Agent, call: ToolCall, context: dict[str, Any], *, accepts_rewrite: bool
) -> tuple[ToolDefinition | None, tuple[str, bool] | None, ToolCall]:
    definition = agent._tools.get(call.name)
    if definition is None:
        return (
            None,
            _runtime_error(
                f"Error: unknown tool {escape_untrusted_markers(call.name)!r}"
            ),
            call,
        )

    invalid = invalid_arguments_message(definition, call.arguments or {})
    if invalid is not None:
        # Before the gate on purpose: a call the model got wrong must not
        # consume an approval, a rate-limit slot, a budget entry or a ledger
        # claim for work that was never going to run.
        return None, _runtime_error(invalid), call

    # Before the chokepoint: a refused call must not consume a budget entry.
    refused = destructive_denial(agent, definition)
    if refused is not None:
        return None, _runtime_error(refused), call
    if not definition.category_declared and ambient_gate_for(agent) is not None:
        # A tool nobody declared keeps running as it always did: the request's
        # policy gates the categories authors wrote down, not a plain callable
        # (refusing those would break every existing typed agent). It still
        # passes the contract, hooks, budget, rate limit and audit.
        note_undeclared_category(definition)
        context = {k: v for k, v in context.items() if k != "autonomy_policy"}

    gated = (
        await _gate(definition, call, context)
        if accepts_rewrite
        else await _gate(definition, call, context, accepts_rewrite=False)
    )
    if isinstance(gated, str):
        return None, _runtime_error(gated), call
    if gated is not None:
        return definition, None, dataclasses.replace(call, arguments=gated)
    return definition, None, call


async def run_prepared_call(
    agent: Agent,
    definition: ToolDefinition,
    call: ToolCall,
    *,
    run_id: str | None = None,
    step: int = 0,
    occurrence: int = 0,
    tenant_id: str | None = None,
    run_arguments: dict[str, Any] | None = None,
    hook_context: dict[str, Any] | None = None,
) -> tuple[str, bool]:
    """Run an already-gated call and render its result.

    Args:
        agent: The owning agent.
        definition: The tool, as resolved by :func:`prepare_tool_call`.
        call: What the model asked for.
        run_id: Identifier shared by every attempt at this run.
        step: Position of the call within the run (legacy ledger key only).
        occurrence: Occurrence of this exact call within the run.
        tenant_id: Tenant mixed into the ledger key; the ambient one when
            ``None``.
        run_arguments: The arguments to run with when a pre-hook had them
            redacted (:func:`gate_tool_call`). The ledger key keeps using
            ``call.arguments``, what the model asked for, so a retry of the
            run still lands on the same key and replays.
        hook_context: The gate context the call was gated with. Its
            ``agent_id`` and ``run_id`` go on the post event, so it names the
            same agent and run as the pre event; ``run_id`` above may be a
            child scope's ledger id and is never used there when this is given.

    Returns:
        tuple[str, bool]: ``(observation, is_error)``.
    """
    started = time.perf_counter()
    keys = _ledger_keys(agent, definition, call, run_id, step, occurrence, tenant_id)
    run_call = (
        call
        if run_arguments is None
        else dataclasses.replace(call, arguments=run_arguments)
    )
    observation, ok, raw = await _dispatch(agent, definition, run_call, run_id, keys)
    await dispatch_post_hook(
        agent,
        definition,
        ok=ok,
        elapsed_ms=(time.perf_counter() - started) * 1000,
        args=run_call.arguments or {},
        result=raw,
        run_id=hook_context.get("run_id") if hook_context is not None else run_id,
        agent_id=hook_context.get("agent_id") if hook_context is not None else None,
    )
    return observation, not ok


async def _dispatch(
    agent: Agent,
    definition: ToolDefinition,
    call: ToolCall,
    run_id: str | None,
    keys: tuple[str, str] | None,
) -> tuple[str, bool, Any]:
    """Run the tool (or replay it), render it; also the raw value for hooks."""
    key = keys[0] if keys is not None else None
    ledger = agent._ledger() if keys is not None else None
    if keys is not None and ledger is not None:
        held = await claim_call(
            ledger,
            keys[0],
            run_id=run_id or "",
            tool=call.name,
            legacy_key=keys[1],
        )
        if held is not None:
            observation, ok = _replayed(call.name, keys[0], held)
            return observation, ok, observation

    try:
        from baselith.core.agent._tool_runtime import invoke_tool

        raw = await invoke_tool(agent, definition, call)
    except control_flow_errors() as exc:
        # Run control, not a tool failure (a nested agent that paused for
        # approval, a cap that was hit): the run stops here, so the model is
        # told nothing and the claim is released for the resume.
        if key is not None and ledger is not None:
            await release_claim(ledger, key, exc)
        raise
    except Exception as exc:
        logger.warning(f"agent tool {call.name} failed: {exc}")
        if key is not None and ledger is not None:
            # Record the failure so the key is re-claimable: the effect did not
            # land, and a retry of this run must be allowed to try again.
            await ledger.fail(key, str(exc))
        # The prefix and the tool name are the runtime's; what the tool said
        # (an HTTP tool may put the remote body in its exception) is bounded,
        # scanned and sealed in the untrusted envelope.
        failure = (
            f"Error: tool {escape_untrusted_markers(call.name)} failed: "
            f"{failure_fragment(call.name, str(exc), fallback=type(exc).__name__)}"
        )
        return failure, False, failure

    observation, ok = render_observation(call.name, _renderable(raw))
    if not observation:
        # A successful SkillResult with neither snapshot nor message renders to
        # "". Every earlier consumer concatenated observations into a prompt,
        # where an empty one simply vanished; this path puts it on the wire as
        # a ``tool_result`` block, and an empty content block is a 400 on some
        # providers. Runtime narration, so it stays outside the envelope.
        observation = _EMPTY_RESULT_NOTE
    if key is not None and ledger is not None:
        # The rendered observation is what is stored, so a replay returns text
        # that is already bounded, scanned and wrapped — re-wrapping it would
        # nest a second envelope around content the model already trusts as
        # data.
        await ledger.complete(key, observation)
    return observation, ok, raw
