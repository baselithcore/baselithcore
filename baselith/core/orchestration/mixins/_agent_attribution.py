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
from baselith.core.observability.agent_spans import agent_span, current_agent_id
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.budget_context import get_active_budget
from baselith.core.orchestration.run_control import check_stop, get_run_control

logger = get_logger(__name__)

__all__ = ["dispatch_attribution", "intent_owner"]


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


@contextlib.contextmanager
def dispatch_attribution(orchestrator: Any, intent: str) -> Iterator[str | None]:
    """Bind the owning plugin and open the agent span for one intent dispatch.

    The agent's display name is the intent, which is what an operator recognises
    in a topology view; its id is qualified with the owning plugin so two
    plugins may register similarly named intents without collapsing into one
    node.

    Args:
        orchestrator: The orchestrator performing the dispatch.
        intent: Intent being dispatched.

    Yields:
        The owning plugin's name, or ``None`` for a core-owned intent.
    """
    owner = intent_owner(orchestrator, intent)
    token = set_plugin_context(owner) if owner else None
    try:
        budget = get_active_budget()
        if owner and budget is not None:
            budget.narrow_to_policy()  # the plugin's own caps, now that it is known
        with agent_span(intent, plugin=owner, kind="handler"):
            # The run has an agent now, and a stop may be about that agent.
            get_run_control().name_agents(intent, owner, current_agent_id())
            check_stop()
            yield owner
    finally:
        if token is not None:
            reset_plugin_context(token)
