"""The run policy at the tool chokepoint.

:func:`hold_to_policy` is the first rule a call meets after the agent contract. It
refuses what the policy forbids outright, and puts on the gate context what the
policy requires of the controls that follow: the lower autonomy level, the
request's approval channel when only the policy asks for a person, and the run's
budget when the caller left it out. Every surface that runs a tool goes through
the chokepoint, so none needs to know about the policy.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration._categories import category_declared, first_undeclared
from baselith.core.orchestration.budget_context import (
    get_active_budget,
    get_request_gate,
)
from baselith.core.orchestration.run_policy import RunPolicy, RunPolicyError
from baselith.core.orchestration.run_policy_scope import (
    effective_run_policy,
    refuse_wider,
)

__all__ = ["DelegatedScopeError", "gate_applies", "hold_to_policy"]

logger = get_logger(__name__)

_DECLARE_IT: Final = (
    "treated as destructive; the enterprise-secure profile refuses it. Declare the "
    "tool's real category ('read_only' for one without side effects)"
)
_CHANNELS: Final = ("human_intervention", "checkpoint")


class DelegatedScopeError(PermissionError):
    """A delegation was not granted the scope a tool requires."""


def gate_applies(required_scope: str | None) -> bool:
    """Whether a call with an empty gate context still has a rule to meet."""
    if required_scope:
        return True
    try:
        return effective_run_policy().restricts_tools
    except RunPolicyError:
        return True


def hold_to_policy(
    context: Mapping[str, Any],
    tool_name: str,
    category: str,
    required_scope: str | None = None,
) -> Mapping[str, Any]:
    """Refuse the call, or return the context the remaining controls must read.

    Args:
        context: The call's gate context.
        tool_name: The tool.
        category: Its autonomy category, as the caller resolved it.
        required_scope: The scope a delegation must hold to run it.

    Returns:
        ``context``, or a copy held to the policy.

    Raises:
        DelegatedScopeError: The call runs under a delegation without the scope.
        RunPolicyError: The policy forbids the tool, or is strict and the caller
            asks for more autonomy than it allows.
    """
    _check_scope(tool_name, required_scope)
    policy = effective_run_policy()
    allowed = policy.allowed_tools
    if tool_name in policy.denied_tools or (
        allowed is not None and tool_name not in allowed
    ):
        raise RunPolicyError(
            f"Tool '{tool_name}' is not allowed by the run policy '{policy.name}'"
        )
    if not category_declared(category):
        if policy.declared_tools_only:
            raise RunPolicyError(
                f"Tool '{tool_name}' declares no category and the run policy "
                f"'{policy.name}' refuses such tools: give it its real one "
                "('read_only' for a tool without side effects)"
            )
        if first_undeclared(tool_name):
            logger.warning(
                "tool_without_category",
                extra={"tool": tool_name, "hint": _DECLARE_IT},
            )
    added = _autonomy(policy, context, category)
    if policy.caps_loop and context.get("loop_budget") is None:
        budget = get_active_budget()
        if budget is not None:
            added["loop_budget"] = budget
    return {**context, **added} if added else context


def _check_scope(tool_name: str, required: str | None) -> None:
    """Scopes cap a delegation only: a person acting for themselves has roles."""
    if not required:
        return
    from baselith.core.auth.principal import current_principal
    from baselith.core.auth.scopes import scope_satisfied

    principal = current_principal()
    if principal is None or principal.scopes is None:
        return
    if not scope_satisfied(principal.scopes, required):
        raise DelegatedScopeError(
            f"Tool '{tool_name}' requires the scope '{required}', which this "
            "delegation was not granted"
        )


def _autonomy(
    policy: RunPolicy, context: Mapping[str, Any], category: str
) -> dict[str, Any]:
    """The policy's level where it is lower, with a channel to ask on."""
    ceiling = policy.autonomy
    if ceiling is None:
        return {}
    own = context.get("autonomy_policy")
    if own is not None:
        if own.level <= ceiling.level:
            return {}
        refuse_wider(policy, "agent", ("autonomy",))
    added: dict[str, Any] = {"autonomy_policy": ceiling}
    # The run is asking, not the agent, so it asks where the run asks. An agent
    # whose own policy wants this approval keeps its own channel.
    asked_by_own = own is not None and own.requires_approval(category)
    gate = get_request_gate()
    if (
        gate is not None
        and not asked_by_own
        and all(context.get(channel) is None for channel in _CHANNELS)
    ):
        added.update({channel: getattr(gate, channel) for channel in _CHANNELS})
    return added
