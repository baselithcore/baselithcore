"""The enable step of the hot-reload controller.

Boot, lazy activation, ``enable`` and ``reload`` all end here: load the plugin
if it is not loaded, apply the load gates, initialize, register, publish. A
plugin that fails at any point is left ``failed`` with the reason recorded and
with nothing of it running.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger

from ._env import merge_plugin_dotenv
from ._hotreload_deps import check_dependencies
from ._initialize import PluginInitError, as_plugin_error, initialize_plugin
from .config_file import HOST_KEYS
from .interface import Plugin
from .lifecycle import PluginLifecycleManager, PluginState
from .load_gates import (
    GateViolation,
    PluginGateError,
    compat_gate,
    config_gate,
    resolve_gate_stage,
)

if TYPE_CHECKING:
    from .loader import PluginLoader
    from .metrics import PluginMetricsCollector
    from .registry import PluginRegistry
    from .resource_analyzer import PluginDiscovery

logger = get_logger(__name__)

#: ``(plugin name, directory name) -> configuration``.
ConfigProvider = Callable[[str, str], dict[str, Any]]

_ENABLEABLE = (
    PluginState.DISCOVERED,
    PluginState.DISABLED,
    PluginState.FAILED,
    PluginState.LOADED,
    None,
)
#: Nothing of the plugin has run yet.
_PRELOADABLE = (PluginState.DISCOVERED, None)


class EnableMixin:
    """Activation logic of :class:`~baselith.core.plugins.hotreload.HotReloadController`."""

    loader: PluginLoader
    registry: PluginRegistry
    lifecycle: PluginLifecycleManager
    _metrics: PluginMetricsCollector
    _backstage_exporter: Any
    _runtime_activation_hook: Any
    _config_provider: ConfigProvider | None
    _reload_lock: asyncio.Lock

    def resolve_plugin_name(self, plugin_name: str) -> str:
        """Map a directory or manifest name onto the manifest name."""
        raise NotImplementedError

    def _configured(self, plugin_name: str) -> dict[str, Any]:
        """The configuration the host holds for a plugin nobody passed one for."""
        if self._config_provider is None:
            return {}
        try:
            directory = self.loader.resolve_plugin_dir(plugin_name).name
        except FileNotFoundError:
            directory = plugin_name
        return self._config_provider(plugin_name, directory)

    async def preload_plugin(self, plugin_name: str, config: dict[str, Any]) -> bool:
        """Import and construct a plugin without starting it.

        For a process that forks: done before the fork, the cost is paid once and
        every child enables the plugin from there. The version gate applies first,
        as on any load.

        Args:
            plugin_name: Directory or manifest name of the plugin.
            config: Its configuration.

        Returns:
            Whether the plugin is loaded. One that is not is tried again, and its
            failure reported, when it is enabled.
        """
        async with self._reload_lock:
            plugin_name = self.resolve_plugin_name(plugin_name)
            if self.lifecycle.get_state(plugin_name) not in _PRELOADABLE:
                return True
            discovery = self._discover(plugin_name)
            if discovery is not None:
                try:
                    _admit_version(discovery, [])
                except PluginGateError:
                    return False
            return await self._load(plugin_name, dict(config)) is not None

    async def _do_enable(
        self, plugin_name: str, config: dict[str, Any] | None = None
    ) -> bool:
        """
        Inner enable logic — must be called with ``_reload_lock`` already held.

        Args:
            plugin_name: Directory or manifest name of the plugin.
            config: Its configuration; ``None`` means the one the host holds.

        Returns:
            Whether the plugin is active.
        """
        plugin_name = self.resolve_plugin_name(plugin_name)
        state = self.lifecycle.get_state(plugin_name)

        if state == PluginState.ACTIVE:
            logger.info(f"Plugin {plugin_name} is already active")
            return True
        if state not in _ENABLEABLE:
            logger.error(f"Cannot enable plugin {plugin_name} in state {state}")
            return False

        start_time = self._metrics.record_load_start(plugin_name)
        was_registered = self.registry.get(plugin_name) is not None
        was_suppressed = self.registry.is_suppressed(plugin_name)
        violations: list[GateViolation] = []
        lifecycle_name = plugin_name

        try:
            if config is None:
                config = self._configured(plugin_name)
            # Copied: the plugin's .env is merged into it.
            config = dict(config)
            given = set(config)
            # Read from disk, so a corrected manifest counts, and before any of
            # the plugin's code is imported.
            discovery = self._discover(plugin_name)
            if discovery is not None:
                _admit_version(discovery, violations)

            plugin = self.lifecycle.get_plugin_instance(plugin_name)
            if state in (PluginState.DISCOVERED, None) or plugin is None:
                plugin = await self._load(plugin_name, config)
                if plugin is None:
                    return False
            else:
                self._merge_dotenv(plugin_name, plugin, config)
            if discovery is None:
                _admit_version(plugin, violations)

            # The loader keys lifecycle state by the plugin's *manifest* name,
            # which may differ from the config/directory key used to enable it
            # (``browser_agent`` vs ``browser-agent``). Use it for the state
            # transitions, so they update the record the loader created.
            lifecycle_name = (
                getattr(getattr(plugin, "metadata", None), "name", None) or plugin_name
            )

            if not check_dependencies(plugin, self.registry, self.lifecycle):
                raise PluginGateError("Unmet dependencies")
            if not config_gate(
                plugin,
                config,
                host_keys=HOST_KEYS | (set(config) - given),
                stage=resolve_gate_stage(),
                violations=violations,
            ):
                raise _refusal(violations)

            await self.lifecycle.transition_to_initializing(lifecycle_name)
            await initialize_plugin(plugin, config)
            await self._publish(plugin_name, plugin)
            await self.lifecycle.transition_to_active(lifecycle_name)
        except (Exception, SystemExit, asyncio.CancelledError) as raised:
            cancelled = isinstance(raised, asyncio.CancelledError)
            error = (
                PluginInitError("the activation was cancelled before it finished")
                if cancelled
                else as_plugin_error(raised)
            )
            logger.error(
                f"Failed to enable plugin {plugin_name}: {error}",
                exc_info=not isinstance(error, PluginGateError),
            )
            await self.lifecycle.transition_to_failed(lifecycle_name, error)
            await self._withdraw(plugin_name, unregister=not was_registered)
            if was_suppressed:
                self.registry.suppress_discovered_plugin(plugin_name)
            self._metrics.record_load_complete(plugin_name, start_time, success=False)
            self._metrics.record_error(plugin_name, error)
            if cancelled:
                raise
            return False
        finally:
            # Last: loading the plugin starts a new metadata record.
            self.lifecycle.record_gate_violations(
                lifecycle_name, [violation.as_dict() for violation in violations]
            )

        self._metrics.record_load_complete(plugin_name, start_time, success=True)
        self._metrics.record_enable(plugin_name)
        logger.info(f"Successfully enabled plugin: {plugin_name}")
        return True

    def _discover(self, plugin_name: str) -> PluginDiscovery | None:
        """The plugin's manifest as it is on disk; ``None`` without a valid one."""
        try:
            plugin_dir = self.loader.resolve_plugin_dir(plugin_name)
        except FileNotFoundError:
            return None
        return self.loader.resource_analyzer.discover_plugin(plugin_dir)

    async def _load(self, plugin_name: str, config: dict[str, Any]) -> Plugin | None:
        """Import and instantiate the plugin; ``None`` when that failed."""
        try:
            plugin_dir = self.loader.resolve_plugin_dir(plugin_name)
        except FileNotFoundError:
            logger.error("Plugin directory not found for %s", plugin_name)
            return None
        plugin = await self.loader.load_plugin(
            plugin_dir, config=config, initialize=False
        )
        # The loader records the reason when it has one.
        if (
            plugin is None
            and self.lifecycle.get_state(plugin_name) != PluginState.FAILED
        ):
            await self.lifecycle.transition_to_failed(
                plugin_name, PluginInitError("Failed to load plugin")
            )
        return plugin

    def _merge_dotenv(
        self, plugin_name: str, plugin: Plugin, config: dict[str, Any]
    ) -> None:
        """Give an instance that is enabled again the ``.env`` values it loaded with."""
        try:
            plugin_dir = self.loader.resolve_plugin_dir(plugin_name)
        except FileNotFoundError:
            return
        merge_plugin_dotenv(
            plugin_dir, plugin_name, config, plugin.metadata.environment_variables
        )

    async def _publish(self, plugin_name: str, plugin: Plugin) -> None:
        """Register an initialized plugin and run the host's activation hooks."""
        if self.registry.get(plugin_name) is None:
            self.registry.register(plugin)
        self.registry.unsuppress_discovered_plugin(plugin_name)
        if self._backstage_exporter is not None:
            self._backstage_exporter.register_plugin_hook(self.lifecycle, plugin)
        if self._runtime_activation_hook is not None:
            hook_result = self._runtime_activation_hook(plugin)
            if inspect.isawaitable(hook_result):
                await hook_result

    async def _withdraw(self, plugin_name: str, *, unregister: bool) -> None:
        """Stop what a failed activation left running."""
        try:
            if unregister and self.registry.get(plugin_name) is not None:
                await self.registry.unregister(plugin_name)
            else:
                await self.registry.cancel_plugin_tasks(plugin_name)
        except Exception as exc:
            logger.error(f"Could not clean up after plugin {plugin_name}: {exc}")


def _admit_version(
    subject: Plugin | PluginDiscovery, violations: list[GateViolation]
) -> None:
    """Apply the compatibility gate to the core bounds.

    Plugin dependencies are left to :func:`check_dependencies`, which also knows
    whether they are active.

    Raises:
        PluginGateError: The plugin is refused.
    """
    if not compat_gate(
        subject, None, stage=resolve_gate_stage(), violations=violations
    ):
        raise _refusal(violations)


def _refusal(violations: list[GateViolation]) -> PluginGateError:
    """The error recorded for a plugin the last violation refused."""
    last = violations[-1]
    return PluginGateError(f"{last.gate} gate: {'; '.join(last.problems)}")


__all__ = ["ConfigProvider", "EnableMixin"]
