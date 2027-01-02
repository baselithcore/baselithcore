"""Attribute a flow dispatch to its owning plugin and to an agent span.

An intent dispatch is the framework's unit of agent work: the orchestrator
picks the handler registered for an intent and hands it the query. Two things
have to be true for the duration of that call, and until now only the first
was:

1. the **plugin context** names the handler's owning plugin, so downstream
   seams (notably the central per-plugin LLM policy) bill the work correctly;
2. an **agent span** is open, so the trace stream records which agent ran, under
   which parent, and for which plugin — the data a topology view is built from.

Both are scoped to exactly the same call, so they belong in one context manager
rather than two nested blocks at every dispatch site. Keeping the body here also
keeps :mod:`baselith.core.orchestration.mixins.execution` under the module size cap.

Domain-agnostic: it knows about intents, handlers and owners, never about what
any particular handler does.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any

from baselith.core.context import reset_plugin_context, set_plugin_context
from baselith.core.observability.agent_spans import (
    RunningAgent,
    current_traceparent,
    link_trace,
    open_agent_span,
    running_agent,
)
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.budget_context import get_active_budget
from baselith.core.orchestration.run_control import check_stop, get_run_control
from baselith.core.orchestration.run_failure import result_error_code

logger = get_logger(__name__)

__all__ = [
    "dispatch_attribution",
    "dispatch_span",
    "intent_owner",
    "settle_attribution",
]


def intent_owner(orchestrator: Any, intent: str) -> str | None:
    """Return the plugin owning *intent*'s flow handler, or ``None``.

    ``None`` covers three cases that need no distinction here: the orchestrator
    has no registry, the intent is core-owned, or the lookup failed. Attribution
    is best-effort — a registry that raises must not break a dispatch.

    Args:
        orchestrator: The orchestrator performing the dispatch.
        intent: Intent being dispatched.

    Returns:
        The owning plugin's name, or ``None`` when it cannot be determined.
    """
    registry = getattr(orchestrator, "plugin_registry", None)
    if registry is None:
        return None
    try:
        owner = registry.get_flow_handler_owner(intent)
    except Exception:
        logger.debug("flow_handler_owner_lookup_failed", exc_info=True)
        return None
    return owner or None


def _continue_trace(manager: Any | None) -> None:
    """Link a resumed run to the trace it left, and record the one it is in now.

    The run's checkpoint carries it: the process that resumes a run knows
    nothing else about the one that started it. Saved with the next step.
    """
    state = getattr(manager, "checkpoint", None)
    if state is None:
        return
    link_trace(getattr(state, "traceparent", None))
    state.traceparent = current_traceparent() or state.traceparent


def settle_attribution(agent: RunningAgent, result: dict[str, Any]) -> None:
    """Mark the dispatch's agent span failed when the result says the run did.

    A handler that raises is recorded as the exception passes; one that reports
    the failure in its result, and an answer the output guard withheld, leave the
    span the same way. A cancelled run is an error to its caller, and not a
    failure of the agent.
    """
    code = result_error_code(result)
    if code is not None and not result.get("cancelled"):
        agent.fail(code)


@contextlib.contextmanager
def dispatch_span(
    orchestrator: Any, intent: str, manager: Any | None = None
) -> Iterator[RunningAgent]:
    """Open the agent span of one dispatch, for as long as its run can still fail.

    Args:
        orchestrator: The orchestrator performing the dispatch.
        intent: Intent being dispatched.
        manager: The run's checkpoint manager, when it has one.

    Yields:
        The agent; :func:`dispatch_attribution` makes it the current one.
    """
    owner = intent_owner(orchestrator, intent)
    with open_agent_span(intent, plugin=owner, kind="handler") as agent:
        _continue_trace(manager)
        yield agent


@contextlib.contextmanager
def dispatch_attribution(
    orchestrator: Any,
    intent: str,
    manager: Any | None = None,
    *,
    agent: RunningAgent | None = None,
) -> Iterator[str | None]:
    """Bind the owning plugin and open the agent span for one intent dispatch.

    The agent's display name is the intent, which is what an operator recognises
    in a topology view; its id is qualified with the owning plugin so two
    plugins may register similarly named intents without collapsing into one
    node.

    Args:
        orchestrator: The orchestrator performing the dispatch.
        intent: Intent being dispatched.
        manager: The run's checkpoint manager, when it has one.
        agent: From :func:`dispatch_span`; a span is opened here when omitted.

    Yields:
        The owning plugin's name, or ``None`` for a core-owned intent.
    """
    owner = intent_owner(orchestrator, intent)
    with contextlib.ExitStack() as bound:
        if owner:
            bound.callback(reset_plugin_context, set_plugin_context(owner))
        budget = get_active_budget()
        if owner and budget is not None:
            budget.narrow_to_policy()  # the plugin's own caps, now that it is known
        if agent is None:
            agent = bound.enter_context(dispatch_span(orchestrator, intent, manager))
        bound.enter_context(running_agent(agent))
        # The run has an agent now, and a stop may be about that agent.
        get_run_control().name_agents(intent, owner, agent.id)
        check_stop()
        yield owner
