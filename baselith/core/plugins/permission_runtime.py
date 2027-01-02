"""Shared runtime for the declared-permission checks.

Three chokepoints consult a plugin's ``permissions:`` block — outbound egress
(:mod:`baselith.core.plugins.egress`), tool invocation and secret reads
(:mod:`baselith.core.plugins.access`). They ask the same three questions in the same
order, and getting that order wrong in one of them is how a staged rollout
starts denying traffic it promised not to:

1. Is a plugin bound to this call at all? Core traffic is never gated.
2. What mode is the deployment in? ``off`` never consults a declaration. A run
   policy that enforces them (the ``enterprise-secure`` profile) outranks it.
3. Did this plugin *declare* anything? One that did not is not migrated yet,
   and is never refused — that is what makes ``enforce`` safe to switch on.

A declaration that could not be read is not an absent one: in ``enforce`` the
call is refused. That includes a process with no resolver installed.

Only after all three does the declaration decide. This module owns that
sequence once, as :func:`decide`, so the three guards cannot drift apart.

It also owns the resolver seam: the lookup from a plugin name to its parsed
permissions is *installed* by the app lifespan rather than imported, so no
guard depends on registry load order and a test can drive one directly.
"""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum

from baselith.core.context import get_current_plugin
from baselith.core.observability.logging import get_logger
from baselith.core.plugins.permissions import (
    PermissionMode,
    PluginPermissions,
    resolve_permission_mode,
)

logger = get_logger(__name__)

__all__ = [
    "Decision",
    "PermissionsResolver",
    "decide",
    "permissions_for",
    "set_permissions_resolver",
]

#: Lookup from plugin name to its declared permissions.
PermissionsResolver = Callable[[str], "PluginPermissions | None"]
_RESOLVER: PermissionsResolver | None = None


class Decision(str, Enum):
    """What a guard should do with one call."""

    ALLOW = "allow"
    #: Outside the declaration, but the mode only observes: proceed and report.
    WARN = "warn"
    DENY = "deny"


def set_permissions_resolver(resolver: PermissionsResolver | None) -> None:
    """Install the lookup from plugin name to its declared permissions.

    Args:
        resolver: Callable taking a plugin name and returning its
            :class:`~baselith.core.plugins.permissions.PluginPermissions`, or ``None``
            when the plugin is unknown. Pass ``None`` to clear.
    """
    global _RESOLVER
    _RESOLVER = resolver
    if resolver is not None:
        resolve_permission_mode()  # a mistyped mode is reported at start-up


def permissions_for(plugin: str) -> PluginPermissions | None:
    """The declared permissions of ``plugin``, or ``None`` when unknown.

    ``None`` means "not migrated", the permissive branch everywhere, so a
    lookup that fails raises instead of returning it. With no resolver there is
    nothing to fail: :func:`decide` refuses first where it has to.
    """
    return None if _RESOLVER is None else _RESOLVER(plugin)


def _policy_enforces() -> bool:
    """Whether the run policy holds plugins to what they declare."""
    from baselith.core.orchestration.run_policy import RunPolicyError
    from baselith.core.orchestration.run_policy_scope import effective_run_policy

    try:
        return effective_run_policy().plugin_permissions_enforced
    except RunPolicyError:
        return True


def decide(
    allows: Callable[[PluginPermissions], bool],
) -> tuple[Decision, str, PermissionMode]:
    """Resolve one guarded call against the bound plugin's declaration.

    Args:
        allows: Predicate answering whether the declaration covers this call.
            Called only once the three preconditions above hold, so it never
            has to reason about them itself.

    Returns:
        ``(decision, plugin_name, mode)``. ``plugin_name`` is empty when no
        plugin is bound, in which case the decision is always
        :attr:`Decision.ALLOW`.
    """
    plugin = get_current_plugin() or ""
    if not plugin:
        return Decision.ALLOW, "", PermissionMode.WARN

    mode = resolve_permission_mode()
    if not mode.enforces and _policy_enforces():
        mode = PermissionMode.ENFORCE
    if mode is PermissionMode.OFF:
        return Decision.ALLOW, plugin, mode

    if _RESOLVER is None and mode.enforces:
        logger.error(
            "plugin_permissions_unavailable",
            extra={"plugin": plugin, "mode": mode.value},
        )
        return Decision.DENY, plugin, mode
    try:
        permissions = permissions_for(plugin)
    except Exception:
        # Unknown is not "declared nothing": where declarations are enforced the
        # call is refused, elsewhere it proceeds and is reported.
        logger.warning(
            "plugin_permissions_lookup_failed",
            extra={"plugin": plugin, "mode": mode.value},
            exc_info=True,
        )
        return (Decision.DENY if mode.enforces else Decision.WARN), plugin, mode
    if permissions is None or not permissions.declared:
        return Decision.ALLOW, plugin, mode

    if allows(permissions):
        return Decision.ALLOW, plugin, mode
    return (Decision.DENY if mode.enforces else Decision.WARN), plugin, mode
