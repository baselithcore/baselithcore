"""The checkpoint a typed agent takes from the durable request it runs in.

An agent a handler builds for itself was durable only if the handler passed
``checkpoint=``. The ones that did not still paused for approval durably, because
the gate reads the request's checkpoint on its own, and that is the worst of both:
the run resumed from the top, and everything approved and done before the pause
was done again. With two approvals in one run, the first payment was made twice.

Such an agent now records its turns and calls under a scope of the request's
checkpoint, as a crew or a colony started from a handler already does, and a
resumed run replays them. An explicit ``checkpoint=`` is used as given; outside a
durable request nothing changes.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from baselith.core.orchestration.call_keys import canonical_arguments
from baselith.core.orchestration.checkpoint_scope import enclosing_unit

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.agent.agent import Agent
    from baselith.core.services.llm.messages import Message

__all__ = ["inherited_checkpoint"]


def _digest(value: Any) -> str:
    text = canonical_arguments(value)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def inherited_checkpoint(
    agent: Agent[Any], prompt: str, history: Sequence[Message] | None
) -> Any | None:
    """The scope ``agent`` records this run under, or ``None`` for none.

    The scope is found again by what the agent *is* (its name, tools, model and
    output type) and then by what it was asked. The second may differ on a resume
    (a prompt often carries the time, or what memory returned), so it is a
    preference and not a condition
    (:meth:`~baselith.core.orchestration.checkpoint_scope.CheckpointScope.adoptable_scope`).

    Args:
        agent: The agent about to run.
        prompt: Its prompt.
        history: The turns it starts from.
    """
    parent = enclosing_unit()
    adoptable = getattr(parent, "adoptable_scope", None)
    if parent is None or adoptable is None:
        return None
    if getattr(getattr(parent, "root", parent), "finished", False):
        # Left running by a handler that already answered: not part of the run.
        return None
    kind = {
        "name": getattr(agent, "name", None),
        "tools": sorted(agent._tools),
        "model": agent.model,
        "output": getattr(agent.output_type, "__name__", None),
    }
    asked = {"prompt": prompt, "turns": len(history or ())}
    return adoptable(f"agent-{_digest(kind)}", asked)
