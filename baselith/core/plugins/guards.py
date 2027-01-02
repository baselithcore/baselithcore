"""Install the declared-permission guards for a loaded plugin registry.

The guards live in :mod:`baselith.core.plugins.egress` and :mod:`baselith.core.plugins.access`;
what they need is a lookup from a plugin name to its parsed permissions. That
lookup is the registry, and wiring it is plugin machinery — not something the
API lifespan should carry, which is why it lives here rather than inline in
:mod:`baselith.core.api.lifespan`.

Call once, after the registry has loaded its plugins::

    from baselith.core.plugins.guards import install_plugin_guards

    install_plugin_guards(plugin_registry)

Installing is safe regardless of ``BASELITH_PLUGIN_PERMISSIONS``: the mode is
resolved per call, so a deployment can move from ``warn`` to ``enforce``
without restarting anything, and a plugin that declared nothing is never
refused in either.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.run_policy_scope import set_plugin_runtime_lookup
from baselith.core.plugins.access import install_secret_guard, uninstall_secret_guard
from baselith.core.plugins.egress import (
    install_egress_guard,
    set_permissions_resolver,
    uninstall_egress_guard,
)
from baselith.core.plugins.hook_grants import (
    registry_hook_lookup,
    set_hook_plugin_lookup,
)
from baselith.core.plugins.permissions import PluginPermissions, PluginRuntime

if TYPE_CHECKING:
    from baselith.core.orchestration.run_policy import RunPolicy

logger = get_logger(__name__)

__all__ = [
    "install_plugin_guards",
    "install_unresolved_guards",
    "uninstall_plugin_guards",
]


def install_plugin_guards(
    registry: Any,
    declared_on_disk: Callable[[str], PluginPermissions] | None = None,
    runtime_on_disk: Callable[[str], PluginRuntime | None] | None = None,
) -> None:
    """Point the egress and secret guards, and the tool-hook grant, at ``registry``.

    The tool-hook grant (:mod:`baselith.core.plugins.hook_grants`) needs the same
    name-to-plugin lookup, and needs it only once every plugin has loaded,
    which is exactly when this runs.

    A plugin's code runs in processes that never start it: a job it queued, or
    one of a plugin that ``worker: false`` keeps out of the worker. Its
    declaration holds there too, so it is read from its manifest.

    Args:
        registry: The loaded plugin registry; anything with a ``get(name)``
            returning a plugin whose ``metadata.permissions`` is a
            :class:`~baselith.core.plugins.permissions.PluginPermissions`.
        declared_on_disk: Reads the declaration of a plugin that is not started
            here, and raises when there is none to read.
        runtime_on_disk: The same, for its ``runtime:`` block.
    """

    def _permissions(name: str) -> PluginPermissions | None:
        plugin = registry.get(name)
        if plugin is not None:
            permissions: PluginPermissions = plugin.metadata.permissions
            return permissions
        return None if declared_on_disk is None else declared_on_disk(name)

    def _runtime(name: str) -> RunPolicy | None:
        plugin = registry.get(name)
        if plugin is not None:
            block = getattr(plugin.metadata, "runtime", None)
        else:
            block = None if runtime_on_disk is None else runtime_on_disk(name)
        return block.policy(name) if isinstance(block, PluginRuntime) else None

    set_permissions_resolver(_permissions)
    set_plugin_runtime_lookup(_runtime)
    set_hook_plugin_lookup(registry_hook_lookup(registry))
    install_egress_guard()
    install_secret_guard()
    logger.info("🔐 Plugin permission guards installed (egress, secrets, tools)")


def install_unresolved_guards() -> None:
    """Install the guards in a process whose plugins could not be read.

    With no declaration to look up, a call made for a plugin is refused where
    declarations are enforced (see :mod:`baselith.core.plugins.permission_runtime`).
    Without the guards it would not even be asked about.
    """
    install_egress_guard()
    install_secret_guard()


def uninstall_plugin_guards() -> None:
    """Remove the guards and forget the resolver. Intended for tests."""
    uninstall_egress_guard()
    uninstall_secret_guard()
    set_permissions_resolver(None)
    set_plugin_runtime_lookup(None)
    set_hook_plugin_lookup(None)
