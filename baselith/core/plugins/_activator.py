"""Activating plugins at run time: which ones, in which order, with what config.

Shared by every process that hosts plugins. The API adds the HTTP side (routers,
static files) on top of it in :mod:`baselith.core.api._plugin_runtime`; a queue
worker, which serves nothing, uses it as it is.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping
from typing import Any

from baselith.core.observability.logging import get_logger

from ._activation_backoff import ActivationBackoff
from ._ast_utils import match_config_key
from .config_file import plugin_enabled, read_plugin_configs
from .discovery import is_bundled_install_dir
from .lifecycle import PluginState
from .version import is_compat_enforcement_enabled

logger = get_logger(__name__)


class PluginActivator:
    """Brings discovered plugins into service, dependencies first."""

    def __init__(
        self,
        registry: Any,
        configs: dict[str, dict[str, Any]],
        lifecycle_manager: Any,
        hot_reload_controller: Any,
    ) -> None:
        self._registry = registry
        self._configs = configs
        self._lifecycle = lifecycle_manager
        self._hot_reload = hot_reload_controller
        self._activation_lock = asyncio.Lock()
        # Remembers failed lazy activations so request traffic does not retry
        # them (re-hash + re-import under the global locks) on every call.
        self.activation_backoff = ActivationBackoff()

    def configured_plugin_config(
        self, plugin_name: str, directory_name: str
    ) -> dict[str, Any]:
        """The plugin's block in the config file, as the file is now.

        What an operator's ``enable`` or ``reload`` uses when it carries no
        configuration. A file that is missing or cannot be read leaves the
        configuration the process started with.

        Args:
            plugin_name: The plugin's manifest name.
            directory_name: The plugin's directory name.
        """
        configs = read_plugin_configs()
        if not configs:
            return self.get_plugin_runtime_config(plugin_name)
        key = match_config_key(configs, directory_name, plugin_name)
        return configs[key] if key is not None else {}

    def get_plugin_runtime_config(self, plugin_name: str) -> dict[str, Any]:
        discovery = self._registry.get_discovered_plugin(plugin_name)
        if discovery is not None:
            candidates = (
                plugin_name,
                discovery.directory_name,
                discovery.directory_name.replace("_", "-"),
                discovery.directory_name.replace("-", "_"),
            )
            for candidate in candidates:
                if candidate in self._configs:
                    return self._configs[candidate]

        return self._configs.get(plugin_name, {})

    def _enabled(self, discoveries: Mapping[str, Any]) -> Iterator[str]:
        """The discovered plugins the config file enables, by manifest name.

        Iterates the *discovered* plugins (keyed by canonical manifest name),
        not the raw config keys: a directory/config key (``my_plugin``) may
        differ from the manifest name (``MyPlugin``), and lifecycle state
        is keyed by the canonical name. Enablement goes through
        :func:`baselith.core.plugins.config_file.plugin_enabled` — the rule discovery
        already applied — so a block without ``enabled:`` (or no config file
        at all) activates the plugin instead of discovering it and leaving it
        dormant. A plugin shipped inside the installed wheel is opt-in: it
        activates only when the config names it.
        """
        for canonical_name, discovery in discoveries.items():
            if plugin_enabled(
                self._configs,
                discovery.directory_name,
                canonical_name,
                bundled=is_bundled_install_dir(discovery.plugin_dir),
            ):
                yield canonical_name

    async def preload(self, discoveries: Mapping[str, Any]) -> None:
        """Import the code of every enabled plugin, starting none of them."""
        for name in self._enabled(discoveries):
            try:
                await self._hot_reload.preload_plugin(
                    name, self.get_plugin_runtime_config(name)
                )
            except Exception as exc:
                logger.error("Plugin preload %s raised: %s", name, exc, exc_info=True)

    async def auto_activate(self, discoveries: Mapping[str, Any]) -> None:
        """Activate every discovered plugin the config file enables."""
        for canonical_name in self._enabled(discoveries):
            try:
                activated = await self.activate_plugin_for_runtime(canonical_name)
            except Exception as exc:
                logger.error(
                    "Plugin auto-activation %s raised: %s",
                    canonical_name,
                    exc,
                    exc_info=True,
                )
                continue
            if activated:
                logger.info("✅ Plugin auto-activated: %s", canonical_name)
            else:
                logger.warning("❌ Plugin auto-activation failed: %s", canonical_name)

    async def activate_plugin_for_runtime(self, plugin_name: str) -> bool:
        """Lazily activate ``plugin_name`` (and its dependencies).

        A plugin an operator took out of service is refused, here and when it is
        a dependency; that is not a failed attempt, so it starts no backoff.

        Raises:
            PluginActivationBackoffError: A previous attempt failed less than
                ``ACTIVATION_BACKOFF_SECONDS`` ago; nothing is re-attempted.
                Checked again once the lock is held, so requests that queued
                behind a failing attempt do not each repeat it.
        """
        if self._registry.is_suppressed(plugin_name):
            return False
        self.activation_backoff.check(plugin_name)
        async with self._activation_lock:
            if self._lifecycle.get_state(plugin_name) == PluginState.ACTIVE:
                return True
            self.activation_backoff.check(plugin_name)
            try:
                activated = await self._activate_locked(plugin_name, set())
            except Exception:
                self.activation_backoff.record_failure(plugin_name)
                raise
            if not activated:
                self.activation_backoff.record_failure(plugin_name)
            return activated

    async def _activate_locked(self, plugin_name: str, _in_progress: set[str]) -> bool:
        """Activate ``plugin_name`` after its dependencies — **transitively**.

        Must be called with ``self._activation_lock`` held. Recurses so a
        dependency's *own* dependencies are activated first: e.g. activating a
        plugin that depends on ``menu-graph`` (which in turn depends on the
        ``document-sources`` infra plugin) now pulls ``document-sources`` up
        the chain instead of enabling ``menu-graph`` while its dependency is
        still dormant (which fails the dependency check with "not loaded").
        The lock is a non-reentrant ``asyncio.Lock``, so recursion stays
        lock-free and re-uses the single acquisition from the public entry
        point; ``_in_progress`` guards against dependency cycles.

        A dependency that is not in the enabled discovery set blocks the
        plugin (fail-closed), unless ``BASELITH_ENFORCE_PLUGIN_COMPAT=false``
        downgrades that to a warning: the dependency is then skipped, never
        activated. An enabled dependency that fails to activate always blocks.
        """
        if self._lifecycle.get_state(plugin_name) == PluginState.ACTIVE:
            return True
        if plugin_name in _in_progress:
            # Dependency cycle — stop recursing; the enable step's own
            # dependency check remains the backstop for a genuine cycle.
            return True
        _in_progress.add(plugin_name)

        if self._registry.is_suppressed(plugin_name):
            logger.warning(
                "Refusing to auto-activate plugin %s: it was taken out of service",
                plugin_name,
            )
            return False

        discovery = self._registry.get_discovered_plugin(plugin_name)
        if discovery is None:
            # Not in the enabled discovery set: ``discover_plugins`` skips any
            # plugin the operator set ``enabled: false`` (or, under
            # config-filtering, one absent from the config), so ``None`` means
            # "operator did not enable this". Refuse to auto-activate it — even
            # transitively as someone else's dependency — instead of falling
            # through to ``activate_plugin`` (whose ``_do_enable`` accepts a
            # ``None`` lifecycle state and would load it anyway). Fails closed;
            # this path is reachable pre-auth via ``PluginActivationMiddleware``.
            # The compat downgrade below never reaches here for a dependency:
            # it skips one that is not enabled instead of loading it.
            logger.warning(
                "Refusing to auto-activate plugin %s: not in the enabled "
                "discovery set (disabled or absent from config)",
                plugin_name,
            )
            return False

        for dep_name in discovery.metadata.plugin_dependencies.keys():
            if self._lifecycle.get_state(dep_name) == PluginState.ACTIVE:
                continue
            if (
                not is_compat_enforcement_enabled()
                and self._registry.get_discovered_plugin(dep_name) is None
            ):
                # BASELITH_ENFORCE_PLUGIN_COMPAT=false: a dependency the
                # operator did not enable is skipped, never loaded. The enable
                # step's dependency check waives it too and logs the warning,
                # once, on this path and on the operator's enable route alike.
                continue
            if not await self._activate_locked(dep_name, _in_progress):
                logger.error(
                    "Failed to auto-activate dependency %s for %s",
                    dep_name,
                    plugin_name,
                )
                return False

        enabled: bool = await self._hot_reload.activate_plugin(
            plugin_name, self.get_plugin_runtime_config(plugin_name)
        )
        return enabled


__all__ = ["PluginActivator"]
