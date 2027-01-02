"""The plugin system of a process: registry, loader, controller, guards.

Built by the API lifespan and by the queue worker, so both discover the same
plugins under the same rules. What differs is what each does next: the API mounts
routes, a worker only activates.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.plugins import PluginMetadata

logger = get_logger(__name__)

__all__ = ["PluginHost", "PluginResources", "build_plugin_host", "declare_resources"]


@dataclass
class PluginResources:
    """What the enabled plugins said they need.

    Attributes:
        analyzer: The analyzer that read the manifests.
        required: Resources a plugin cannot run without.
        optional: Resources a plugin uses when they are there.
    """

    analyzer: Any
    required: set[str] = field(default_factory=set)
    optional: set[str] = field(default_factory=set)


@dataclass
class PluginHost:
    """The plugin machinery of this process."""

    configs: dict[str, Any]
    registry: Any
    lifecycle: Any
    loader: Any
    controller: Any

    async def discover(self, analyzer: Any) -> dict[str, Any]:
        """Register every enabled plugin as discovered, running none of its code.

        Args:
            analyzer: The process's ``ResourceAnalyzer``; ``None`` finds nothing.

        Returns:
            The discoveries, by manifest name.
        """
        # The loader's merged view (directory scan + the ``baselith.plugins``
        # entry-point group), so a plugin shipped as a wheel is visible to the
        # lazy-import path and not only to an explicit ``load_all_plugins``
        # call. The directory scan still wins on a name clash.
        candidates = self.loader.discover_plugins()
        found: dict[str, Any] = (
            analyzer.discover_plugins(self.configs, extra_dirs=candidates)
            if analyzer
            else {}
        )
        # Plugins shipped inside the installed wheel are opt-in: say which ones
        # a fresh install leaves off and how to turn one on.
        from baselith.core.plugins.discovery import announce_disabled_bundled

        announce_disabled_bundled(self.configs, candidates)
        for name, discovery in found.items():
            self.registry.register_discovered_plugin(discovery)
            await self.lifecycle.transition_to_discovered(
                name,
                metadata={
                    "directory_name": discovery.directory_name,
                    "version": discovery.metadata.version,
                    "description": discovery.metadata.description,
                },
            )
        logger.info("🔌 Discovered %s plugins in lazy-import mode", len(found))
        return found


def plugins_root() -> Path:
    """``PLUGIN_PLUGINS_PATH``: the directory marketplace installs write to."""
    from baselith.core.config.plugins import get_plugin_config

    return Path(get_plugin_config().plugins_path)


def declare_resources(root: Path, configs: dict[str, Any]) -> PluginResources:
    """Read what the enabled plugins need and register a lazy factory for each.

    Nothing is created here: a factory runs when something first asks for its
    resource.

    Args:
        root: The plugins directory.
        configs: The plugin configuration of this process.
    """
    from baselith.core.bootstrap.lazy_init import RESOURCE_FACTORIES
    from baselith.core.di import ServiceRegistry
    from baselith.core.di.lazy_registry import get_lazy_registry
    from baselith.core.interfaces.services import LLMServiceProtocol
    from baselith.core.plugins.discovery import iter_entry_point_plugin_dirs
    from baselith.core.plugins.resource_analyzer import ResourceAnalyzer

    analyzer = ResourceAnalyzer(root)
    # Entry-point plugins ship no directory under plugins/, so their
    # required_resources have to be threaded in explicitly here: otherwise such
    # a plugin is discovered later but activates against a resource (postgres,
    # redis, ...) nobody declared.
    needs = analyzer.analyze_requirements(
        configs, extra_dirs=iter_entry_point_plugin_dirs()
    )
    resources = PluginResources(analyzer, needs["required"], needs["optional"])
    wanted = resources.required | resources.optional
    order = analyzer.get_resource_init_order(wanted)
    logger.info(f"📋 Resource initialization order: {order}")

    lazy_registry = get_lazy_registry()
    for resource in order:
        if resource in RESOURCE_FACTORIES:
            lazy_registry.register_factory(resource, RESOURCE_FACTORIES[resource])
            logger.debug(f"Registered lazy factory for: {resource}")

    if "llm" in wanted:

        async def get_llm() -> Any:
            """The process's LLM service, created on first use."""
            return await lazy_registry.get_or_create("llm")

        ServiceRegistry.register(LLMServiceProtocol, get_llm)  # type: ignore[type-abstract]
        logger.debug("Registered LLM service (lazy)")
    return resources


def _manifest_on_disk(loader: Any) -> Callable[[str], PluginMetadata]:
    """The lookup of what an installed plugin declares, started here or not."""
    from baselith.core.plugins import PluginMetadata
    from baselith.core.plugins.discovery import find_manifest

    @lru_cache(maxsize=256)  # asked on every guarded call
    def _find(name: str) -> PluginMetadata | None:
        for plugin_dir in loader.discover_plugins():
            manifest = find_manifest(plugin_dir)
            try:
                found = manifest and PluginMetadata.from_file(manifest)
            except Exception as exc:
                # If it is the one looked for, the lookup fails: a refusal.
                logger.warning(f"Unreadable manifest in {plugin_dir}: {exc}")
                continue
            if found and found.name == name:
                return found
        return None

    def _declared(name: str) -> PluginMetadata:
        metadata = _find(name)
        if metadata is None:
            raise LookupError(f"plugin {name!r} has no readable manifest here")
        return metadata

    return _declared


def build_plugin_host(root: Path, configs: dict[str, Any]) -> PluginHost:
    """Create the plugin machinery and make it this process's.

    Args:
        root: The plugins directory.
        configs: The plugin configuration of this process.
    """
    from baselith.core.di import ServiceRegistry
    from baselith.core.plugins import (
        HotReloadController,
        PluginLifecycleManager,
        PluginLoader,
        PluginRegistry,
        set_hot_reload_controller,
    )
    from baselith.core.plugins.guards import install_plugin_guards

    lifecycle = PluginLifecycleManager()
    registry = PluginRegistry()
    ServiceRegistry.register(PluginRegistry, registry)
    loader = PluginLoader(root, registry, lifecycle_manager=lifecycle)
    controller = HotReloadController(loader, registry, lifecycle)
    set_hot_reload_controller(controller)
    logger.info("🔄 Hot-reload controller initialized")
    # Declared plugin capabilities: the SSRF guard screens the *address*, these
    # screen which plugin may reach it, read a secret, or invoke a tool. Default
    # mode is `warn`, so a deployment that has not migrated its manifests
    # behaves exactly as before.
    on_disk = _manifest_on_disk(loader)
    install_plugin_guards(
        registry,
        lambda name: on_disk(name).permissions,
        lambda name: on_disk(name).runtime,
    )
    return PluginHost(configs, registry, lifecycle, loader, controller)
