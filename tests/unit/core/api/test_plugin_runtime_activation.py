"""Transitive dependency auto-activation in :class:`PluginRuntimeHooks`.

Regression: lazy runtime activation enabled a plugin's *direct* dependency but
not that dependency's *own* dependencies. A plugin depending on ``menu-graph``
(which depends on the ``document-sources`` infra plugin) failed with
"requires document-sources which is not loaded", because ``menu-graph`` was
enabled while ``document-sources`` was still dormant. Activation must recurse so
transitive infra deps come up first.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.api._plugin_runtime import PluginRuntimeHooks
from baselith.core.plugins import PluginState


@pytest.fixture(autouse=True)
def _compat_gate_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    # The fail-closed tests below pin the default; a developer's environment
    # must not downgrade it under them.
    monkeypatch.delenv("BASELITH_ENFORCE_PLUGIN_COMPAT", raising=False)


class _Lifecycle:
    """Tracks per-plugin state; starts everything dormant (DISCOVERED)."""

    def __init__(self) -> None:
        self.states: dict[str, PluginState] = {}

    def get_state(self, name: str) -> PluginState:
        return self.states.get(name, PluginState.DISCOVERED)


class _Registry:
    def __init__(self, graph: dict[str, dict[str, str]]) -> None:
        self._graph = graph

    def is_suppressed(self, name: str) -> bool:
        return False

    def get_discovered_plugin(self, name: str) -> Any:
        if name not in self._graph:
            return None
        meta = SimpleNamespace(plugin_dependencies=self._graph[name])
        return SimpleNamespace(
            metadata=meta, name=name, directory_name=name.replace("-", "_")
        )


class _HotReload:
    """Records enable order; flips lifecycle state to ACTIVE on enable."""

    def __init__(self, lifecycle: _Lifecycle) -> None:
        self._lifecycle = lifecycle
        self.enabled: list[str] = []

    async def activate_plugin(self, name: str, _config: dict[str, Any]) -> bool:
        self.enabled.append(name)
        self._lifecycle.states[name] = PluginState.ACTIVE
        return True


def _hooks(graph: dict[str, dict[str, str]]) -> tuple[PluginRuntimeHooks, _HotReload]:
    lifecycle = _Lifecycle()
    hot = _HotReload(lifecycle)
    hooks = PluginRuntimeHooks(
        app=SimpleNamespace(),  # type: ignore[arg-type]  # unused by activation path
        plugin_registry=_Registry(graph),
        plugin_configs={},
        lifecycle_manager=lifecycle,
        hot_reload_controller=hot,
    )
    return hooks, hot


@pytest.mark.asyncio
async def test_transitive_dependency_activation_order() -> None:
    # menu-service -> menu-graph -> document-sources
    graph = {
        "menu-service": {"menu-graph": ">=1.0.0"},
        "menu-graph": {"document-sources": ">=1.0.0"},
        "document-sources": {},
    }
    hooks, hot = _hooks(graph)

    assert await hooks.activate_plugin_for_runtime("menu-service") is True
    # Dependency enabled before dependent, all the way down the chain.
    assert hot.enabled == ["document-sources", "menu-graph", "menu-service"]


@pytest.mark.asyncio
async def test_already_active_dependency_not_reenabled() -> None:
    graph = {
        "menu-graph": {"document-sources": ">=1.0.0"},
        "document-sources": {},
    }
    hooks, hot = _hooks(graph)
    hooks._lifecycle.states["document-sources"] = PluginState.ACTIVE

    assert await hooks.activate_plugin_for_runtime("menu-graph") is True
    assert hot.enabled == ["menu-graph"]  # doc-sources already up, not re-enabled


@pytest.mark.asyncio
async def test_dependency_cycle_does_not_recurse_forever() -> None:
    graph = {"a": {"b": "*"}, "b": {"a": "*"}}
    hooks, hot = _hooks(graph)

    # Must terminate (cycle guard) rather than hang / RecursionError.
    assert await hooks.activate_plugin_for_runtime("a") is True
    assert set(hot.enabled) == {"a", "b"}


@pytest.mark.asyncio
async def test_dependency_cycle_is_unchanged_under_the_compat_downgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BASELITH_ENFORCE_PLUGIN_COMPAT", "false")
    graph = {"a": {"b": "*"}, "b": {"a": "*"}}
    hooks, hot = _hooks(graph)

    assert await hooks.activate_plugin_for_runtime("a") is True
    assert set(hot.enabled) == {"a", "b"}


@pytest.mark.asyncio
async def test_compat_downgrade_skips_a_disabled_dependency_without_enabling_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The full chain (and its warning) is in
    # test_plugin_runtime_missing_dependency.py; here only the lazy step.
    monkeypatch.setenv("BASELITH_ENFORCE_PLUGIN_COMPAT", "false")
    graph = {"menu-service": {"secret-plugin": ">=1.0.0"}}  # secret-plugin absent
    hooks, hot = _hooks(graph)

    assert await hooks.activate_plugin_for_runtime("menu-service") is True
    assert hot.enabled == ["menu-service"]  # the disabled one is never enabled


@pytest.mark.asyncio
async def test_disabled_dependency_is_not_auto_activated() -> None:
    # ``secret-plugin`` is absent from discovery (operator set ``enabled:
    # false``, so ``discover_plugins`` skipped it). Activating a dependent must
    # fail closed and NEVER enable the disabled dependency.
    graph = {"menu-service": {"secret-plugin": ">=1.0.0"}}  # secret-plugin absent
    hooks, hot = _hooks(graph)

    assert await hooks.activate_plugin_for_runtime("menu-service") is False
    assert "secret-plugin" not in hot.enabled
    assert hot.enabled == []  # dependent not enabled either — dep failed


@pytest.mark.asyncio
async def test_transitive_disabled_dependency_fails_closed() -> None:
    # menu-service -> menu-graph -> document-sources(disabled/absent).
    # The whole chain must refuse: no plugin in the chain gets enabled.
    graph = {
        "menu-service": {"menu-graph": ">=1.0.0"},
        "menu-graph": {"document-sources": ">=1.0.0"},
        # document-sources intentionally absent from discovery
    }
    hooks, hot = _hooks(graph)

    assert await hooks.activate_plugin_for_runtime("menu-service") is False
    assert hot.enabled == []


@pytest.mark.asyncio
async def test_undiscovered_plugin_activation_refused() -> None:
    hooks, hot = _hooks({})  # nothing discovered
    assert await hooks.activate_plugin_for_runtime("ghost") is False
    assert hot.enabled == []


class _RecordingApp:
    def __init__(self) -> None:
        self.mounts: list[str] = []
        self.router = SimpleNamespace(routes=[])

    def mount(self, path: str, app: Any, name: str = "") -> None:
        self.mounts.append(path)


def test_invalid_plugin_name_not_mounted(tmp_path: Any) -> None:
    app = _RecordingApp()
    hooks = PluginRuntimeHooks(
        app=app,  # type: ignore[arg-type]
        plugin_registry=_Registry({}),
        plugin_configs={},
        lifecycle_manager=_Lifecycle(),
        hot_reload_controller=_HotReload(_Lifecycle()),
    )
    (tmp_path / "index.html").write_text("<html></html>")

    # A name carrying a path separator must never reach ``app.mount``.
    hooks.mount_plugin_static("evil/../../admin", tmp_path)
    assert app.mounts == []

    # A valid slug mounts normally (static + SPA index present).
    hooks.mount_plugin_static("good-plugin", tmp_path)
    assert "/plugins/good-plugin/static" in app.mounts


def _hooks_with_configs(
    graph: dict[str, dict[str, str]], configs: dict[str, dict[str, Any]]
) -> tuple[PluginRuntimeHooks, _HotReload]:
    hooks, hot = _hooks(graph)
    hooks._configs = configs
    return hooks, hot


def _discoveries(*names: str) -> dict[str, Any]:
    return {
        n: SimpleNamespace(
            name=n,
            directory_name=n.replace("-", "_"),
            plugin_dir=Path("plugins") / n.replace("-", "_"),
        )
        for n in names
    }


@pytest.mark.asyncio
async def test_auto_activate_treats_missing_enabled_key_as_enabled() -> None:
    # Regression: startup required an explicit ``enabled: true`` while
    # discovery (and every other loader) treats a missing key as enabled, so a
    # bare ``api_routers: {}`` block was discovered and then left dormant.
    hooks, hot = _hooks_with_configs(
        {"api-routers": {}, "off": {}},
        {"api_routers": {}, "off": {"enabled": False}},
    )
    await hooks.auto_activate(_discoveries("api-routers", "off"))
    assert hot.enabled == ["api-routers"]


@pytest.mark.asyncio
async def test_auto_activate_without_config_file_activates_everything() -> None:
    hooks, hot = _hooks_with_configs({"a": {}, "b": {}}, {})
    await hooks.auto_activate(_discoveries("a", "b"))
    assert hot.enabled == ["a", "b"]


@pytest.mark.asyncio
async def test_auto_activate_isolates_a_failing_plugin() -> None:
    hooks, hot = _hooks_with_configs({"bad": {}, "good": {}}, {})
    original = hot.activate_plugin

    async def _enable(name: str, config: dict[str, Any]) -> bool:
        if name == "bad":
            raise RuntimeError("boom")
        return await original(name, config)

    hot.activate_plugin = _enable  # type: ignore[method-assign]
    await hooks.auto_activate(_discoveries("bad", "good"))
    assert hot.enabled == ["good"]
