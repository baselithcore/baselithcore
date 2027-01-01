"""Plugin runtime mount/activation hooks for the app lifespan.

Extracted from ``baselith.core.api.lifespan`` (module size cap): the closure helpers
that mount plugin routers/static/SPA assets on first activation, on top of the
activation itself (:class:`~baselith.core.plugins._activator.PluginActivator`).
What they mount answers only while the plugin is in service (see
:mod:`baselith.core.plugins._route_guard`).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from baselith.core.api.spa import HashedAssetStaticFiles, SPAStaticFiles
from baselith.core.observability.logging import get_logger
from baselith.core.plugins import apply_late_app_hook
from baselith.core.plugins._activator import PluginActivator
from baselith.core.plugins._route_guard import (
    guard_new_routes,
    is_active,
    is_in_service,
)
from baselith.core.plugins.app_setup import app_hook_applied, mark_routes_stale

logger = get_logger(__name__)

# A plugin name is used verbatim to build URL mount paths (``/{name}`` for the
# SPA, ``/plugins/{name}/static``). Restrict it to a safe slug charset so a
# manifest ``name`` cannot smuggle ``/`` (mount at an arbitrary prefix and
# shadow other routes) or other path-significant characters.
_VALID_PLUGIN_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


class PluginRuntimeHooks(PluginActivator):
    """Mount + lazy-activation seams shared by startup and hot reload."""

    def __init__(
        self,
        app: FastAPI,
        plugin_registry: Any,
        plugin_configs: dict[str, dict[str, Any]],
        lifecycle_manager: Any,
        hot_reload_controller: Any,
    ) -> None:
        super().__init__(
            plugin_registry, plugin_configs, lifecycle_manager, hot_reload_controller
        )
        self._app = app
        # Plugin name -> the instance whose routers, or whose app hook, the app
        # holds. A reload creates a new instance; these stay with the old one.
        self._mounted_routes: dict[str, Any] = {}
        self._hooked: dict[str, Any] = {}
        self._mounted_static: set[str] = set()
        self._mcp_tools: dict[str, list[str]] = {}
        self._mcp_disable_hooked: set[str] = set()

    def mount_plugin_routes(self, plugin: Any) -> None:
        plugin_name = plugin.metadata.name
        if plugin_name in self._mounted_routes:
            return

        prefix = plugin.get_router_prefix()
        logger.debug("Plugin found: %s, prefix: '%s'", plugin_name, prefix)
        routes = self._app.router.routes
        mounted = len(routes)
        try:
            with guard_new_routes(self._app, plugin_name, is_active):
                for router in plugin.get_routers():
                    logger.debug("Mounting router for %s at %s", plugin_name, prefix)
                    self._app.include_router(router, prefix=prefix)
                    logger.info(
                        "🔌 Plugin router mounted: %s%s",
                        prefix,
                        router.prefix if hasattr(router, "prefix") else "",
                    )
        except BaseException:
            # All or nothing: a route left behind would answer instead of the
            # ones a later activation mounts.
            del routes[mounted:]
            raise
        if len(routes) > mounted:
            self._mounted_routes[plugin_name] = plugin

    def mount_plugin_static(self, plugin_name: str, static_path: Path) -> None:
        if plugin_name in self._mounted_static:
            return

        if not _VALID_PLUGIN_NAME.match(plugin_name):
            logger.error(
                "Refusing to mount static/SPA assets for plugin %r: name is "
                "not a valid slug (^[a-z0-9][a-z0-9._-]{0,63}$)",
                plugin_name,
            )
            return

        mount_path = f"/plugins/{plugin_name}/static"
        with guard_new_routes(self._app, plugin_name, is_in_service):
            self._app.mount(
                mount_path,
                HashedAssetStaticFiles(directory=str(static_path)),
                name=f"{plugin_name}-static",
            )

            spa_index = static_path / "index.html"
            if spa_index.exists():
                self._app.mount(
                    f"/{plugin_name}",
                    SPAStaticFiles(directory=str(static_path), html=True),
                    name=f"{plugin_name}-spa",
                )
                logger.info("🔌 Plugin SPA mounted: /%s", plugin_name)

        self._mounted_static.add(plugin_name)
        logger.info("🔌 Plugin static mounted: %s", mount_path)

    async def on_plugin_activated(self, plugin: Any) -> None:
        # Runs after every successful enable — lazy or operator-driven — so an
        # operator re-enable also lifts any backoff left by an earlier failure.
        name = plugin.metadata.name
        self.activation_backoff.clear(name)
        self.mount_plugin_routes(plugin)
        apply_late_app_hook(self._app, plugin)
        if app_hook_applied(self._app, plugin):
            self._hooked.setdefault(name, plugin)
        if any(
            mounted.get(name, plugin) is not plugin
            for mounted in (self._mounted_routes, self._hooked)
        ):
            mark_routes_stale(self._app, name)
        static_path = self._registry.get_all_static_paths().get(name)
        if static_path:
            self.mount_plugin_static(name, static_path)
        self.expose_plugin_mcp_tools(plugin)

    def expose_plugin_mcp_tools(self, plugin: Any) -> None:
        """Register the plugin's MCP tools on the HTTP-mounted server, if any.

        The server is built in ``create_app()`` before any plugin is active,
        so its own bulk registration saw none; this runs per activation
        (startup and hot reload) and withdraws the tools on disable.
        """
        server = getattr(self._app.state, "mcp_server", None)
        if server is None:
            return
        from baselith.core.mcp.plugin_tools import register_plugin_mcp_tools

        name = plugin.metadata.name
        self.withdraw_plugin_mcp_tools(name)
        self._mcp_tools[name] = register_plugin_mcp_tools(server, plugin)
        if name not in self._mcp_disable_hooked:
            # Bound to the name: the lifecycle may hand the hook ``None``.
            async def _withdraw(*_args: Any) -> None:
                self.withdraw_plugin_mcp_tools(name)

            self._lifecycle.register_hook(name, "on_after_disable", _withdraw)
            self._mcp_disable_hooked.add(name)

    def withdraw_plugin_mcp_tools(self, plugin_name: str) -> None:
        names = self._mcp_tools.pop(plugin_name, [])
        server = getattr(self._app.state, "mcp_server", None)
        if server is None or not names:
            return
        from baselith.core.mcp.plugin_tools import unregister_plugin_mcp_tools

        unregister_plugin_mcp_tools(server, names)


__all__ = ["PluginRuntimeHooks"]
