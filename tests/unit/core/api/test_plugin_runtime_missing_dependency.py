"""A dependency the operator did not enable, under ``BASELITH_ENFORCE_PLUGIN_COMPAT``.

The flag's default (on) is fail-closed on every path: a plugin whose declared
``plugin_dependencies`` entry is not in the enabled discovery set stays off.
``BASELITH_ENFORCE_PLUGIN_COMPAT=false`` is the operator's documented warn-only
downgrade of that gate. The bulk loader honoured it; lazy activation (startup
auto-activation and the request-time activator) and the enable step's
dependency check did not, so a deployment that enables a plugin without one of
its declared dependencies could not boot that plugin at all.

These tests drive the real chain — :class:`PluginRuntimeHooks` over a real
:class:`HotReloadController`, :class:`PluginLoader`, :class:`PluginRegistry` and
lifecycle manager, discovering real plugin directories — so both gates on the
path are exercised together. Only a dependency that is *not enabled* is ever
waived: one that is enabled and fails still fails its dependent.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.api._plugin_runtime import PluginRuntimeHooks
from baselith.core.plugins import PluginLoader, PluginRegistry
from baselith.core.plugins.hotreload import HotReloadController
from baselith.core.plugins.lifecycle import PluginLifecycleManager, PluginState
from baselith.core.plugins.resource_analyzer import ResourceAnalyzer

pytestmark = [pytest.mark.unit]

FLAG = "BASELITH_ENFORCE_PLUGIN_COMPAT"

GOOD_BODY = """
from baselith.core.plugins import Plugin


class GoodPlugin(Plugin):
    async def initialize(self, config=None):
        self._initialized = True
"""

BROKEN_BODY = """
from baselith.core.plugins import Plugin


class BrokenPlugin(Plugin):
    async def initialize(self, config=None):
        raise RuntimeError("dependency could not start")
"""


def _write_plugin(root: Path, name: str, body: str, deps: dict[str, str]) -> None:
    plugin_dir = root / name
    plugin_dir.mkdir()
    lines = [f"name: {name}", "version: 1.0.0"]
    if deps:
        lines.append("plugin_dependencies:")
        lines.extend(f"  {dep}: '{spec}'" for dep, spec in deps.items())
    (plugin_dir / "manifest.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (plugin_dir / "plugin.py").write_text(body, encoding="utf-8")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BASELITH_SKIP_INTEGRITY_CHECK", "true")
    monkeypatch.delenv(FLAG, raising=False)
    before = set(sys.modules)
    yield
    for key in set(sys.modules) - before:
        if key.startswith("baselith.plugins."):
            del sys.modules[key]


class _Runtime:
    """The plugin runtime as the lifespan wires it, over a temporary tree.

    The tree holds:

    * ``consumer`` -> ``gatekeeper`` (present in the tree, disabled in config);
    * ``orphan`` -> ``nowhere`` (absent from the tree);
    * ``dependent`` -> ``brittle`` (enabled, raises in ``initialize``).
    """

    def __init__(self, root: Path) -> None:
        _write_plugin(root, "consumer", GOOD_BODY, {"gatekeeper": ">=1.0.0"})
        _write_plugin(root, "gatekeeper", GOOD_BODY, {})
        _write_plugin(root, "orphan", GOOD_BODY, {"nowhere": ">=2.0.0"})
        _write_plugin(root, "dependent", GOOD_BODY, {"brittle": ">=1.0.0"})
        _write_plugin(root, "brittle", BROKEN_BODY, {})
        self.configs: dict[str, dict[str, Any]] = {
            "consumer": {"enabled": True},
            "gatekeeper": {"enabled": False},
            "orphan": {"enabled": True},
            "dependent": {"enabled": True},
            "brittle": {"enabled": True},
        }
        self.registry = PluginRegistry()
        self.lifecycle = PluginLifecycleManager()
        self.loader = PluginLoader(root, self.registry, self.lifecycle)
        self.controller = HotReloadController(
            self.loader, self.registry, self.lifecycle
        )
        self.discoveries = ResourceAnalyzer(root).discover_plugins(self.configs)
        self.hooks = PluginRuntimeHooks(
            app=SimpleNamespace(),  # type: ignore[arg-type]  # no mount on this path
            plugin_registry=self.registry,
            plugin_configs=self.configs,
            lifecycle_manager=self.lifecycle,
            hot_reload_controller=self.controller,
        )

    async def discover(self) -> None:
        for name, discovery in self.discoveries.items():
            self.registry.register_discovered_plugin(discovery)
            await self.lifecycle.transition_to_discovered(name)

    def state(self, name: str) -> PluginState | None:
        return self.lifecycle.get_state(name)


@pytest.fixture
async def runtime(tmp_path: Path) -> _Runtime:
    rt = _Runtime(tmp_path)
    await rt.discover()
    return rt


def _waiver_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records if r.levelno == logging.WARNING and FLAG in r.message
    ]


async def test_the_disabled_dependency_is_not_in_the_enabled_discovery_set(runtime):
    # The premise of every test below: config filtering keeps it out.
    assert "gatekeeper" not in runtime.discoveries
    assert {"consumer", "orphan", "dependent", "brittle"} <= set(runtime.discoveries)


async def test_default_a_dependency_that_is_not_enabled_still_blocks(runtime, caplog):
    with caplog.at_level(logging.INFO):
        assert await runtime.hooks.activate_plugin_for_runtime("consumer") is False

    assert runtime.state("consumer") != PluginState.ACTIVE
    assert runtime.state("gatekeeper") is None  # never loaded
    assert runtime.registry.get("gatekeeper") is None
    refusals = [r for r in caplog.records if "Refusing to auto-activate" in r.message]
    assert len(refusals) == 1 and "gatekeeper" in refusals[0].message
    assert any(
        "Failed to auto-activate dependency" in r.message for r in caplog.records
    )
    assert _waiver_warnings(caplog) == []


@pytest.mark.parametrize("value", ["true", "1", "yes", ""])
async def test_default_holds_for_every_value_that_is_not_falsey(
    runtime, monkeypatch, value
):
    monkeypatch.setenv(FLAG, value)
    assert await runtime.hooks.activate_plugin_for_runtime("orphan") is False
    assert runtime.state("orphan") != PluginState.ACTIVE


async def test_default_the_enable_step_still_refuses_a_missing_dependency(runtime):
    # The operator path (POST /api/plugins/<name>/enable) calls the controller
    # directly: its own dependency check is the gate there.
    assert await runtime.controller.enable_plugin("orphan") is False
    assert runtime.state("orphan") == PluginState.FAILED


@pytest.mark.parametrize("value", ["false", "0", "no", "off"])
async def test_flag_off_a_dependency_absent_from_the_tree_is_warned_and_skipped(
    runtime, monkeypatch, caplog, value
):
    monkeypatch.setenv(FLAG, value)
    with caplog.at_level(logging.INFO):
        assert await runtime.hooks.activate_plugin_for_runtime("orphan") is True

    assert runtime.state("orphan") == PluginState.ACTIVE
    warnings = _waiver_warnings(caplog)
    assert len(warnings) == 1
    assert "orphan" in warnings[0].message and "nowhere" in warnings[0].message
    assert not any("Refusing to auto-activate" in r.message for r in caplog.records)


async def test_flag_off_a_dependency_present_but_disabled_is_skipped_not_loaded(
    runtime, monkeypatch, caplog
):
    monkeypatch.setenv(FLAG, "false")
    with caplog.at_level(logging.INFO):
        assert await runtime.hooks.activate_plugin_for_runtime("consumer") is True

    assert runtime.state("consumer") == PluginState.ACTIVE
    # The operator disabled it: the downgrade never loads it, it only stops
    # it from holding its dependent hostage.
    assert runtime.state("gatekeeper") is None
    assert runtime.registry.get("gatekeeper") is None
    assert "baselith.plugins.gatekeeper" not in sys.modules
    warnings = _waiver_warnings(caplog)
    assert len(warnings) == 1
    assert "consumer" in warnings[0].message and "gatekeeper" in warnings[0].message


async def test_flag_off_an_enabled_dependency_that_fails_still_blocks(
    runtime, monkeypatch, caplog
):
    monkeypatch.setenv(FLAG, "false")
    with caplog.at_level(logging.INFO):
        assert await runtime.hooks.activate_plugin_for_runtime("dependent") is False

    assert runtime.state("brittle") == PluginState.FAILED
    assert runtime.state("dependent") != PluginState.ACTIVE
    assert any(
        "Failed to auto-activate dependency brittle" in r.message
        for r in caplog.records
    )
    assert _waiver_warnings(caplog) == []  # a real failure is never downgraded


async def test_flag_off_the_enable_step_never_waives_an_enabled_dependency(
    runtime, monkeypatch
):
    # ``brittle`` is enabled but not loaded: enabling its dependent directly
    # must still fail on "not loaded", flag or no flag.
    monkeypatch.setenv(FLAG, "false")
    assert await runtime.controller.enable_plugin("dependent") is False
    assert runtime.state("dependent") == PluginState.FAILED


async def test_flag_off_the_warning_is_logged_once_per_activation(
    runtime, monkeypatch, caplog
):
    monkeypatch.setenv(FLAG, "false")
    with caplog.at_level(logging.DEBUG):
        await runtime.hooks.auto_activate(runtime.discoveries)
        assert len(_waiver_warnings(caplog)) == 2  # consumer, orphan: one each
        caplog.clear()
        # Request-time activation of an active plugin does no work and says
        # nothing: no warning per request.
        for _ in range(5):
            assert await runtime.hooks.activate_plugin_for_runtime("consumer") is True
            assert await runtime.hooks.activate_plugin_for_runtime("orphan") is True
    assert _waiver_warnings(caplog) == []

    assert runtime.state("consumer") == PluginState.ACTIVE
    assert runtime.state("orphan") == PluginState.ACTIVE
    assert runtime.state("dependent") != PluginState.ACTIVE
    assert runtime.state("gatekeeper") is None


async def test_flag_off_the_operator_enable_path_warns_and_enables(
    runtime, monkeypatch, caplog
):
    monkeypatch.setenv(FLAG, "false")
    with caplog.at_level(logging.INFO):
        assert await runtime.controller.enable_plugin("orphan") is True
    assert runtime.state("orphan") == PluginState.ACTIVE
    assert len(_waiver_warnings(caplog)) == 1


async def test_default_auto_activate_leaves_the_outcome_of_today(runtime, caplog):
    with caplog.at_level(logging.INFO):
        await runtime.hooks.auto_activate(runtime.discoveries)
    assert runtime.state("consumer") != PluginState.ACTIVE
    assert runtime.state("orphan") != PluginState.ACTIVE
    assert runtime.state("dependent") != PluginState.ACTIVE
    assert runtime.state("gatekeeper") is None
    assert _waiver_warnings(caplog) == []
