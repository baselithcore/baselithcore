"""Safe defaults for a typed agent running outside an orchestrated request.

``Orchestrator.process`` hands every request a SUPERVISED
:class:`~baselith.core.orchestration.autonomy.AutonomyPolicy` and a
:class:`~baselith.core.orchestration.limits.LoopBudget`. A standalone
:class:`~baselith.core.agent.agent.Agent` (or a ``Crew``/``GroupChat`` of them) had
neither: a tool declared ``destructive`` ran without anyone being asked, and
the run was bounded by ``max_iterations`` alone. The two defaults here close
those gaps while keeping the old behaviour one explicit argument away:

* **destructive-tool guard** — a tool explicitly declared
  ``category="destructive"`` is refused, with an error the model reads and a
  log line that says how to opt in. Plain callables (the quickstart path),
  tools left at the default category and every other category run exactly as
  before. ``autonomy_policy=None`` disables the
  guard; an ``AutonomyPolicy`` replaces it with the real approval gate.
* **the request's policy** — an agent left at the default that runs inside an
  orchestrated request is governed by the policy, approval channel and
  checkpoint that request runs under (:func:`ambient_gate_for`), not by this
  guard: the guard is what protects an agent that finds *no* policy.
* **default loop budget** — when no budget is ambient, the run gets one built
  from the orchestrator's own defaults (:class:`LoopLimits`), widened so that
  ``max_iterations`` stays the cap that actually governs the loop.
  ``loop_limits=None`` disables it.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.budget_context import (
    DEFAULT_LIMITS,
    RequestGate,
    get_request_gate,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.orchestration.limits import LoopLimits
    from baselith.core.reasoning.react import ToolDefinition
    from baselith.core.services.llm.tool_calling import ToolCall

logger = get_logger(__name__)

__all__ = [
    "DEFAULT",
    "ambient_gate_for",
    "collect_tools",
    "default_loop_limits",
    "destructive_denial",
    "note_undeclared_category",
    "rejected_call",
    "resolve_loop_limits",
    "shared_loop_limits",
]


#: Default value of ``Agent(autonomy_policy=..., loop_limits=...)``: the safe
#: default, as opposed to an explicit ``None`` (opt out).
DEFAULT: Final[Any] = DEFAULT_LIMITS


def collect_tools(
    tools: Sequence[Callable[..., Any] | ToolDefinition],
) -> dict[str, ToolDefinition]:
    """Normalise an agent's tools into ``ToolDefinition``s keyed by name.

    A plain callable is wrapped with the default (undeclared) category; a
    ``ToolDefinition`` is kept as given. A later entry with the same name
    replaces an earlier one.

    Args:
        tools: Plain callables or explicit ``ToolDefinition``s.

    Returns:
        The tools by name, in declaration order, then ``search_tools`` when
        some of them are searchable.
    """
    from baselith.core.reasoning.react import ToolDefinition

    definitions = [ToolDefinition.of(tool) for tool in tools]
    by_name = {definition.name: definition for definition in definitions}
    if not any(definition.searchable for definition in definitions):
        return by_name
    from baselith.core.reasoning.tool_search import with_tool_search

    return with_tool_search(by_name)


def default_loop_limits(max_iterations: int) -> LoopLimits:
    """The budget a standalone run gets when nothing ambient bounds it.

    The orchestrator's defaults (``budget_usd``, ``max_tool_calls``, and the
    ``ORCHESTRATOR_LOOP_MAX_TOKENS`` / ``ORCHESTRATOR_LOOP_MAX_SECONDS``
    settings), with the iteration cap raised to at least the agent's own so a
    run with ``max_iterations=40`` still ends on its own cap rather than on a
    budget it never asked for.

    Args:
        max_iterations: The caller's own iteration cap.

    Returns:
        LoopLimits: The caps to bind.
    """
    from baselith.core.orchestration.limits import LoopLimits

    limits = LoopLimits()
    if limits.max_iterations >= max_iterations:
        return limits
    return replace(limits, max_iterations=max_iterations)


def shared_loop_limits() -> LoopLimits:
    """The default budget a multi-agent run (group chat, swarm batch) shares.

    Every participant ``Agent.run`` reuses the ambient budget instead of
    binding its own, so per-run counters would be summed across agents: a
    chat of typed agents that each take a few iterations per turn would end
    rounds early on a shared 25-iteration cap. The iteration and tool-call
    caps are therefore lifted (each agent still has its own ``max_iterations``
    and the chat its ``max_rounds``); the dollar, token and wall-clock caps —
    the ones that bound cost — stay the orchestrator's defaults.

    Returns:
        LoopLimits: The caps to bind.
    """
    from baselith.core.orchestration.limits import LoopLimits
    from baselith.core.orchestration.run_policy_scope import effective_run_policy

    lifted = LoopLimits(
        max_iterations=_UNBOUNDED_COUNT, max_tool_calls=_UNBOUNDED_COUNT
    )
    # Where the policy caps the counters the sum is what it caps: said by the
    # profile, so not worth the warning a hand-built budget gets.
    return lifted.narrow(effective_run_policy().limits)


#: Effectively no cap on a counter (cost caps still apply).
_UNBOUNDED_COUNT: Final[int] = 1_000_000


def resolve_loop_limits(limits: Any, max_iterations: int) -> LoopLimits | None:
    """Turn a ``loop_limits`` argument into the caps to bind, or ``None``.

    Args:
        limits: :data:`DEFAULT`, an explicit ``LoopLimits``, or ``None``.
        max_iterations: The caller's own iteration cap.

    Returns:
        LoopLimits | None: The caps for a fresh budget, or ``None`` to bind
        none.
    """
    if limits is DEFAULT:
        return default_loop_limits(max_iterations)
    return limits  # type: ignore[no-any-return]


def ambient_gate_for(agent: Any) -> RequestGate | None:
    """The orchestrated request's approval controls, when they govern ``agent``.

    ``Orchestrator.process`` publishes its autonomy policy, approval channel
    and checkpoint (:func:`~baselith.core.orchestration.budget_context.activate_request_gate`).
    An agent a plugin handler builds inside the request carries none of its
    own, and used to run every tool unasked. It now takes the request's:

    * an agent given its own policy (an ``AutonomyPolicy``, or ``None`` to opt
      out) governs itself, exactly as before;
    * an agent left at the default is gated by the request's policy, with the
      request's channel and checkpoint, so approvals pause or refuse the same
      way they do for the request's own tools;
    * with no request, or a request that published no policy, there is nothing
      to find and the destructive-tool guard stays armed.

    Args:
        agent: The owning agent.

    Returns:
        RequestGate | None: The gate to read the controls from, or ``None``.
    """
    if not getattr(agent, "_guard_destructive", False):
        return None
    if getattr(agent, "_autonomy_policy", None) is not None:
        return None
    gate = get_request_gate()
    if gate is None or gate.autonomy_policy is None:
        return None
    return gate


def note_undeclared_category(definition: ToolDefinition) -> None:
    """Say once that the request's policy cannot gate a tool nobody declared.

    A tool left at the default category runs inside a request exactly as it did
    before the request's policy reached nested agents: refusing plain
    callables (the quickstart path) would break every existing typed agent. It
    also means such a tool is *not* held for approval, which an operator should
    be told, so this logs once per tool name how to have it gated.

    Args:
        definition: The resolved tool, left at the default category.
    """
    from baselith.core.orchestration._categories import first_undeclared

    if not first_undeclared(definition.name):
        return
    logger.warning(
        "agent_tool_undeclared_category_not_gated",
        extra={
            "tool": definition.name,
            "hint": "the request's autonomy policy gates declared categories only: "
            "pass ToolDefinition(category=...) with the tool's real category "
            "('read_only' for a side-effect-free tool) to have it gated",
        },
    )


def destructive_denial(agent: Any, definition: ToolDefinition) -> str | None:
    """The refusal for a destructive tool under the standalone guard, if any.

    The guard applies only while it is armed (the ``autonomy_policy``
    argument was left at its default) and no host has injected a policy on
    the instance, and only to a tool whose author explicitly declared
    ``category="destructive"`` (:attr:`ToolDefinition.category_declared`). A
    plain callable, or a ``ToolDefinition`` left at the default category, is
    never refused here — it runs exactly as it did before the guard existed.
    Inside an orchestrated request (an ``Agent`` a plugin handler builds) the
    guard stands down **only when the request published a policy** the agent
    is gated by (:func:`ambient_gate_for`); with none to find, it stays armed,
    so a nested agent is never less guarded than the same agent standalone.

    Args:
        agent: The owning agent.
        definition: The resolved tool.

    Returns:
        str | None: Runtime narration for the model, or ``None`` to proceed.
    """
    from baselith.core.orchestration.autonomy import DESTRUCTIVE
    from baselith.core.orchestration.tool_output import escape_untrusted_markers

    if not getattr(agent, "_guard_destructive", False):
        return None
    if getattr(agent, "_autonomy_policy", None) is not None:
        return None
    if ambient_gate_for(agent) is not None:
        return None
    if not definition.category_declared:
        return None
    if definition.normalized_category() != DESTRUCTIVE:
        return None
    name = escape_untrusted_markers(definition.name)
    logger.warning(
        "agent_destructive_tool_refused",
        extra={
            "tool": definition.name,
            "hint": "pass autonomy_policy=AutonomyPolicy(...) to gate it, "
            "or autonomy_policy=None to allow it unguarded",
        },
    )
    return (
        f"Error: tool {name!r} is declared destructive and was not run: this "
        "agent has no approval policy, so destructive tools are refused. Do not "
        "retry it; continue without it or tell the user it needs approval. "
        "(Operator: construct the Agent with autonomy_policy=AutonomyPolicy(...) "
        "to gate it through approval, or autonomy_policy=None to allow it.)"
    )


def rejected_call(
    context: dict[str, Any],
    call: ToolCall,
    code: str,
    message: str,
    definition: ToolDefinition | None = None,
) -> tuple[None, tuple[str, bool], ToolCall]:
    """Turn a call down before the chokepoint, which would have recorded it."""
    from baselith.core.orchestration.step_record import note_rejected_call

    category = "unknown" if definition is None else definition.normalized_category()
    note_rejected_call(context, call.name, code, category=category)
    return None, (message, True), call
