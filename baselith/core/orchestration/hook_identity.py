"""Who and where a tool call belongs to, for the tool-hook events.

A hook that correlates calls (the result of one with the arguments of the
next) needs the same agent, run and tenant on both phases of every call. Each
call site used to work these out on its own, and got different answers; this
module is the one place they are derived.
"""

from __future__ import annotations

from typing import Any

__all__ = ["agent_id_of", "ambient_tenant", "declared_agent_name", "run_id_of"]


def _nonempty(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def ambient_tenant() -> str | None:
    """The bound tenant, or None outside a request or under strict isolation."""
    try:
        from baselith.core.context import get_current_tenant_id

        return get_current_tenant_id()
    except Exception:  # silent-ok: an unbound tenant is a normal CLI/eval case
        return None


def declared_agent_name(validator: Any) -> str | None:
    """The ``AgentContract.name`` behind a contract validator, if any."""
    return _nonempty(getattr(validator, "agent_name", None))


def agent_id_of(agent: Any) -> str | None:
    """A stable identifier of ``agent``, or None when it has none.

    An explicit ``agent_id`` attribute (set by a host, the way ``_tool_hooks``
    is) wins; otherwise the name the agent's contract declares. Never an
    object id or a class repr: those name an instance, not an agent.

    Args:
        agent: A ReAct agent, a typed agent or anything with the same
            optional attributes.

    Returns:
        The identifier, or None.
    """
    explicit = _nonempty(getattr(agent, "agent_id", None))
    if explicit is not None:
        return explicit
    return declared_agent_name(getattr(agent, "_contract_validator", None))


def run_id_of(checkpoint: Any) -> str | None:
    """The run-level id of a checkpoint (a scope's ``run_id`` is its root's).

    Never the per-scope ledger id: approvals, resume and hook correlation all
    address the run.
    """
    return _nonempty(getattr(checkpoint, "run_id", None))
