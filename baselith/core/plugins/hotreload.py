"""Hot-reload controller for runtime plugin management."""

from __future__ import annotations

import asyncio
from typing import Any

from baselith.core.observability.logging import get_logger

from ._enable import ConfigProvider, EnableMixin
from ._hotreload_deps import (
    build_dependency_graph,
    find_dependent_plugins,
    sort_names_by_dependencies,
)
from .lifecycle import PluginLifecycleManager, PluginState
from .lifecycle_events import emit_lifecycle_event
from .loader import PluginLoader
from .metrics import get_metrics_collector
from .registry import PluginRegistry

logger = get_logger(__name__)


class HotReloadController(EnableMixin):
    """
    Manages runtime plugin enable/disable/reload without server restart.

    Features:
    - Hot-reload individual plugins
    - Safe enable/disable with dependency checking
    - Resource cleanup on unload

    A plugin's HTTP routes are mounted once per process: after a reload they
    still run the code they were mounted with, which the management API reports
    as ``restart_required``.

    A reload is **not** transactional. The outgoing generation is disabled,
    unloaded and its modules purged *before* the new one is enabled, so a
    failed re-enable leaves the plugin not running: there is no rollback to the
    previous generation. :meth:`reload_plugin` returns ``False`` in that case;
    fix the plugin and reload again. (The signed plugin updater, not this
    controller, is what swaps a plugin atomically and rolls back.)
    """

    def __init__(
        self,
        loader: PluginLoader,
        registry: PluginRegistry,
        lifecycle_manager: PluginLifecycleManager,
    ):
        """
        Initialize hot-reload controller.

        Args:
            loader: Plugin loader instance
            registry: Plugin registry instance
            lifecycle_manager: Lifecycle manager instance
        """
        self.loader = loader
        self.registry = registry
        self.lifecycle = lifecycle_manager
        self._reload_lock = asyncio.Lock()
        self._metrics = get_metrics_collector()
        # Optional: BackstageProvider for pattern-cache invalidation on reload.
        # Set via set_backstage_exporter() after construction.
        self._backstage_exporter: Any = None
        self._runtime_activation_hook: Any = None
        self._config_provider: ConfigProvider | None = None

    def set_backstage_exporter(self, exporter: Any) -> None:
        """
        Register a BackstageProvider so its pattern cache is invalidated
        automatically whenever a plugin is reloaded or disabled.

        Args:
            exporter: A BackstageProvider instance (typed as Any to avoid a
                      circular import between hotreload and exporters).
        """
        self._backstage_exporter = exporter

    def set_runtime_activation_hook(self, hook: Any) -> None:
        """Register an app-specific callback executed after a plugin is enabled."""
        self._runtime_activation_hook = hook

    def set_config_provider(self, provider: ConfigProvider) -> None:
        """Register where a plugin's configuration comes from.

        Args:
            provider: Called with the plugin's manifest name and directory name
                when ``enable`` or ``reload`` was given no configuration.
        """
        self._config_provider = provider

    def resolve_plugin_name(self, plugin_name: str) -> str:
        """Map a caller-supplied plugin name onto its canonical manifest name.

        Callers (admin routes, config files, the runtime activator) address a
        plugin by its directory name or by its manifest name, and the two
        differ for several shipped plugins (``coding_agent`` vs
        ``coding-agent``). The loader keys lifecycle state, the registry and
        its module cache by the *manifest* name, so every lookup made with a
        directory name missed — a disable reported "state None" and a second
        enable loaded a duplicate instance.

        Args:
            plugin_name: Directory or manifest name of the plugin.

        Returns:
            The manifest name when it can be resolved, otherwise
            ``plugin_name`` unchanged.
        """
        if self.lifecycle.get_state(plugin_name) is not None:
            return plugin_name
        for manifest_name, package in self.loader._module_packages.items():
            if package == plugin_name:
                return manifest_name
        try:
            plugin_dir = self.loader.resolve_plugin_dir(plugin_name)
        except FileNotFoundError:
            return plugin_name
        discovery = self.loader.resource_analyzer.discover_plugin(plugin_dir)
        return discovery.name if discovery else plugin_name

    async def _do_disable(self, plugin_name: str) -> bool:
        """
        Inner disable logic — must be called with ``_reload_lock`` already held.
        """
        plugin_name = self.resolve_plugin_name(plugin_name)
        state = self.lifecycle.get_state(plugin_name)

        if state == PluginState.DISABLED:
            logger.info(f"Plugin {plugin_name} is already disabled")
            return True

        if state not in (PluginState.ACTIVE, PluginState.LOADED):
            logger.error(f"Cannot disable plugin {plugin_name} in state {state}")
            return False

        try:
            dependent_plugins = self._find_dependent_plugins(plugin_name)
            if state == PluginState.ACTIVE and dependent_plugins:
                logger.error(
                    f"Cannot disable {plugin_name}: required by {dependent_plugins}"
                )
                return False

            await self.registry.unregister(plugin_name)
            self.registry.suppress_discovered_plugin(plugin_name)
            await self.lifecycle.transition_to_disabled(plugin_name)
            self._metrics.record_disable(plugin_name)

            if self._backstage_exporter is not None:
                self._backstage_exporter.invalidate_pattern_cache(plugin_name)

            logger.info(f"Successfully disabled plugin: {plugin_name}")
            return True

        except Exception as e:
            logger.error(f"Failed to disable plugin {plugin_name}: {e}", exc_info=True)
            self._metrics.record_error(plugin_name, e)
            return False

    async def enable_plugin(
        self, plugin_name: str, config: dict[str, Any] | None = None
    ) -> bool:
        """
        Enable a plugin at an operator's request.

        Args:
            plugin_name: Name of plugin to enable
            config: Configuration to use instead of the one the host holds

        Returns:
            True if successfully enabled
        """
        async with self._reload_lock:
            ok = await self._do_enable(plugin_name, config)
        await emit_lifecycle_event("enable", plugin_name, ok)
        return ok

    async def activate_plugin(
        self, plugin_name: str, config: dict[str, Any] | None = None
    ) -> bool:
        """
        Enable a plugin because traffic needs it.

        Same as :meth:`enable_plugin`, except that a plugin an operator took out
        of service stays out: a request or an intent is not a decision to bring
        it back.

        Args:
            plugin_name: Name of plugin to activate
            config: Configuration to use instead of the one the host holds

        Returns:
            True if the plugin is active
        """
        async with self._reload_lock:
            # Under the lock: a disable may have been queued ahead of this call.
            if self.registry.is_suppressed(self.resolve_plugin_name(plugin_name)):
                logger.info(
                    f"Plugin {plugin_name} is not in service; not activating it"
                )
                return False
            ok = await self._do_enable(plugin_name, config)
        await emit_lifecycle_event("enable", plugin_name, ok)
        return ok

    async def disable_plugin(self, plugin_name: str) -> bool:
        """
        Disable an active plugin.

        Args:
            plugin_name: Name of plugin to disable

        Returns:
            True if successfully disabled
        """
        async with self._reload_lock:
            ok = await self._do_disable(plugin_name)
        await emit_lifecycle_event("disable", plugin_name, ok)
        return ok

    async def reload_plugin(
        self, plugin_name: str, config: dict[str, Any] | None = None
    ) -> bool:
        """
        Reload a plugin (disable + re-enable).

        Args:
            plugin_name: Name of plugin to reload
            config: Configuration to use instead of the one the host holds

        Returns:
            True if successfully reloaded
        """
        async with self._reload_lock:
            plugin_name = self.resolve_plugin_name(plugin_name)
            state = self.lifecycle.get_state(plugin_name)

            if state not in (
                PluginState.ACTIVE,
                PluginState.DISABLED,
                PluginState.FAILED,
            ):
                logger.error(f"Cannot reload plugin {plugin_name} in state {state}")
                return False

            was_active = state == PluginState.ACTIVE
            start_time = self._metrics.record_reload_start(plugin_name)

            try:
                if was_active:
                    if not await self._do_disable(plugin_name):
                        await emit_lifecycle_event("reload", plugin_name, False)
                        return False

                await self.lifecycle.transition_to_unloading(plugin_name)
                await self.lifecycle.remove_plugin(plugin_name)

                # Stop the outgoing generation's background work before its
                # modules are purged. ``_do_disable`` already does this via
                # registry.unregister for an ACTIVE plugin; a reload from
                # DISABLED/FAILED never went through that path, and a task
                # surviving the module purge would run against code that is no
                # longer importable.
                cancelled = await self.registry.cancel_plugin_tasks(plugin_name)
                if cancelled:
                    logger.info(
                        "Cancelled %d background task(s) before reloading %s",
                        cancelled,
                        plugin_name,
                    )

                if plugin_name in self.loader._loaded_modules:
                    self.loader._unload_module(plugin_name)

                success = await self._do_enable(plugin_name, config)

                self._metrics.record_reload_complete(
                    plugin_name, start_time, success=success
                )

                if success:
                    logger.info(f"Successfully reloaded plugin: {plugin_name}")
                    if self._backstage_exporter is not None:
                        self._backstage_exporter.invalidate_pattern_cache(plugin_name)
                else:
                    logger.error(f"Failed to reload plugin: {plugin_name}")

                await emit_lifecycle_event("reload", plugin_name, success)
                return success

            except Exception as e:
                logger.error(
                    f"Error reloading plugin {plugin_name}: {e}", exc_info=True
                )
                self._metrics.record_reload_complete(
                    plugin_name, start_time, success=False
                )
                self._metrics.record_error(plugin_name, e)
                await emit_lifecycle_event("reload", plugin_name, False)
                return False

    def find_dependent_plugins(self, plugin_name: str) -> list[str]:
        """Public: the **active** plugins that depend on ``plugin_name``.

        A non-empty list is exactly what blocks a disable (see
        :meth:`_do_disable`) — callers (control planes, UIs) can query it to
        explain *why* a disable is refused, or to compute a safe teardown order,
        instead of surfacing a bare failure.

        Args:
            plugin_name: Name of plugin to check.

        Returns:
            Names of active plugins declaring ``plugin_name`` as a dependency.
        """
        return self._find_dependent_plugins(plugin_name)

    def _find_dependent_plugins(self, plugin_name: str) -> list[str]:
        """Active plugins that declare ``plugin_name`` as a dependency."""
        return find_dependent_plugins(plugin_name, self.registry, self.lifecycle)

    async def reload_all_plugins(
        self, configs: dict[str, dict[str, Any]] | None = None
    ) -> dict[str, bool]:
        """
        Reload all active plugins.

        Args:
            configs: Configurations to use, per plugin, instead of the ones the
                host holds

        Returns:
            Dictionary mapping plugin names to reload success status
        """
        configs = configs or {}
        results = {}

        active_plugins = list(self.lifecycle.get_active_plugins())

        # Sort by dependencies (reload dependencies first)
        sorted_plugins = self._sort_by_dependencies(active_plugins)

        for plugin_name in sorted_plugins:
            config = configs.get(plugin_name)
            success = await self.reload_plugin(plugin_name, config)
            results[plugin_name] = success

        return results

    def _sort_by_dependencies(self, plugin_names: list[str]) -> list[str]:
        """Order ``plugin_names`` so dependencies come first."""
        return sort_names_by_dependencies(plugin_names, self.registry)

    def get_reload_status(self) -> dict[str, Any]:
        """
        Get status of all plugins for reload operations.

        Returns:
            Status dictionary with plugin states and dependencies
        """
        return {
            "lifecycle": self.lifecycle.get_lifecycle_summary(),
            "dependency_graph": self._build_dependency_graph(),
        }

    def _build_dependency_graph(self) -> dict[str, list[str]]:
        """Build dependency graph for visualization."""
        return build_dependency_graph(self.registry)
