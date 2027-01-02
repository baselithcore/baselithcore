"""The loop's side of agents-as-tools (:mod:`baselith.core.agent.as_tool`).

A wrapper built by ``agent_tool`` runs *inside* a tool call of the agent that
owns it, so three things the loop knows have to reach it without the model
being able to name them: which agents are already running (the depth and cycle
guard), which checkpoint scope the call belongs to (so a resumed run replays
the nested agent's turns), and which approval policy the nested agent is
governed by (so a standalone parent's own policy is not silently dropped on the
way down).

Everything here is inert for a tool that is not an agent tool: the loop asks
:func:`is_agent_tool` first, and a deployment that never builds one pays one
attribute lookup per call. This module is small and import-light on purpose; the
wrapper itself lives in ``as_tool`` and is imported only by code that uses it.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final

__all__ = [
    "AGENT_TOOL_ATTR",
    "bind_call_scope",
    "calling_agent",
    "chain_depth",
    "draw_call_scope",
    "is_agent_tool",
    "is_running",
    "nested_checkpoint",
    "published_gate",
]

#: Attribute ``agent_tool`` sets on a wrapper's function; holds the nested agent.
AGENT_TOOL_ATTR: Final = "__baselith_agent_tool__"

#: The agents currently running, outermost first, as ``id(agent)``. It lists
#: the agents that made an agent-tool call, never the one about to be entered.
_CHAIN: ContextVar[tuple[int, ...]] = ContextVar("baselith_agent_chain", default=())

#: The checkpoint scope the running agent-tool call was given, for the wrapper
#: to take. Cleared inside the nested run, so a call nested deeper takes its
#: own scope from the ambient checkpoint instead of reusing this one.
_CALL_SCOPE: ContextVar[Any | None] = ContextVar(
    "baselith_agent_call_scope", default=None
)


def is_agent_tool(definition: Any) -> bool:
    """Whether ``definition`` is a tool built by ``agent_tool``."""
    return getattr(getattr(definition, "fn", None), AGENT_TOOL_ATTR, None) is not None


def chain_depth() -> int:
    """How many agents are running above the one a wrapper is about to enter."""
    return len(_CHAIN.get())


def is_running(agent: Any) -> bool:
    """Whether ``agent`` is already one of the agents running above this call."""
    return id(agent) in _CHAIN.get()


@contextmanager
def calling_agent(agent: Any, definition: Any) -> Iterator[None]:
    """Name ``agent`` as running, for the duration of one of its agent-tool calls.

    Only an agent-tool call is recorded: any other tool cannot start a nested
    agent through the wrapper, and a plain tool must stay free of side
    bookkeeping.

    Args:
        agent: The agent making the call.
        definition: The tool being called.
    """
    if not is_agent_tool(definition):
        yield
        return
    chain = _CHAIN.get()
    if chain and chain[-1] == id(agent):
        yield
        return
    token = _CHAIN.set((*chain, id(agent)))
    try:
        yield
    finally:
        _CHAIN.reset(token)


def _digest(arguments: Mapping[str, Any]) -> str:
    from baselith.core.orchestration.call_keys import canonical_arguments

    text = canonical_arguments(dict(arguments))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _scope_of(parent: Any, name: str, arguments: Mapping[str, Any]) -> Any | None:
    """``parent``'s child scope for one call of the agent tool ``name``."""
    scope = getattr(parent, "scope", None)
    if not callable(scope):
        return None
    return scope("agent_tool", {"tool": name, "arguments": _digest(arguments)})


def draw_call_scope(
    definition: Any, checkpoint: Any | None, name: str, arguments: Mapping[str, Any]
) -> Any | None:
    """The child scope of ``checkpoint`` for one agent-tool call, or ``None``.

    Called on every pass of a durable run, a replayed call included, before
    the call's step is looked up: a scope's occurrence is drawn when it is
    asked for, so a call that replays (its body never runs) must still draw
    it, or the next identical call would land on the replayed one's records.

    Args:
        definition: The tool being called.
        checkpoint: The run's checkpoint manager or scope, if any.
        name: The tool's name.
        arguments: The arguments the model gave.

    Returns:
        The scope, or ``None`` for any other tool or a run without a checkpoint.
    """
    if checkpoint is None or not is_agent_tool(definition):
        return None
    return _scope_of(checkpoint, name, arguments)


@contextmanager
def bind_call_scope(scope: Any | None) -> Iterator[None]:
    """Hand ``scope`` to the agent-tool call running inside the block."""
    token = _CALL_SCOPE.set(scope)
    try:
        yield
    finally:
        _CALL_SCOPE.reset(token)


@contextmanager
def nested_checkpoint(name: str, arguments: Mapping[str, Any]) -> Iterator[Any | None]:
    """The checkpoint scope a nested agent runs under, bound as the ambient one.

    The scope the loop drew for this call when the calling agent is durable;
    otherwise, inside a durable request, a child of the ambient checkpoint
    (the same shape a crew gives its tasks). With neither, ``None``: the
    nested agent is not durable, exactly as its parent is not.

    Args:
        name: The wrapper's tool name.
        arguments: The arguments the model gave.

    Yields:
        The scope to pass as ``checkpoint=``, or ``None``.
    """
    from baselith.core.orchestration.checkpoint_scope import (
        bind_checkpoint,
        current_checkpoint,
    )

    scope = _CALL_SCOPE.get()
    if scope is None:
        ambient = current_checkpoint()
        scope = _scope_of(ambient, name, arguments) if ambient is not None else None
    token = _CALL_SCOPE.set(None)
    try:
        with bind_checkpoint(scope):
            yield scope
    finally:
        _CALL_SCOPE.reset(token)


@contextmanager
def published_gate(agent: Any, context: Mapping[str, Any]) -> Iterator[None]:
    """Let nested agents inherit their parent's approval policy and contract.

    An agent built inside an orchestrated request is gated by the request's
    policy, approval channel and checkpoint, which the orchestrator publishes.
    A standalone agent that carries its *own* policy published nothing, so an
    agent it ran through ``agent_tool`` fell back to the destructive-tool guard
    and ignored it. For an agent that has agent tools, its own policy, channel
    and checkpoint are published for the duration of its tool calls.

    The tool contract travels the same way, on its own terms: the contract this
    agent answers to (its own, else the one it inherited) is the one the agents
    it runs answer to, policy or no policy. Otherwise handing a task to a nested
    agent would be a way around the list of tools the parent may call. Its hook
    registry travels with the contract, for the same reason.

    Nothing is published when the agent has no agent tool, or when what is
    ambient already says the same: a request that published a policy keeps it,
    as it always did.

    Args:
        agent: The agent about to run its tool calls.
        context: Its gate context (``gate_context``).
    """
    from baselith.core.orchestration.budget_context import (
        activate_request_gate,
        deactivate_request_gate,
        get_request_gate,
    )

    if not any(is_agent_tool(t) for t in agent._tools.values()):
        yield
        return
    policy = getattr(agent, "_autonomy_policy", None)
    contract = context.get("contract_validator")
    ambient = get_request_gate()
    governed = ambient is not None and ambient.autonomy_policy is not None
    hooks = context.get("tool_hooks")
    same_contract = contract is (ambient.contract_validator if ambient else None)
    same_hooks = hooks is (ambient.tool_hooks if ambient else None)
    if (policy is None or governed) and same_contract and same_hooks:
        yield
        return
    if governed and ambient is not None:
        # The request's policy stays in force; only the contract is this
        # agent's to hand down.
        policy = ambient.autonomy_policy
        controls: dict[str, Any] = {
            "autonomy_policy": policy,
            "human_intervention": ambient.human_intervention,
            "checkpoint": ambient.checkpoint,
        }
    else:
        controls = {
            key: context.get(key)
            for key in ("autonomy_policy", "human_intervention", "checkpoint")
        }
    controls["contract_validator"] = contract
    controls["tool_hooks"] = hooks
    controls["run_id"] = context.get("run_id") or (ambient.run_id if ambient else None)
    token = activate_request_gate(
        {key: value for key, value in controls.items() if value is not None},
        autonomy_policy=policy,
    )
    try:
        yield
    finally:
        deactivate_request_gate(token)
