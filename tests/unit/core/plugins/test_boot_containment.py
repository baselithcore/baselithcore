"""One faulty plugin never stops the host from booting."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from baselith.core.plugins._initialize import (
    DEFAULT_INIT_TIMEOUT_SECONDS,
    PluginInitError,
    get_init_timeout_seconds,
    initialize_plugin,
)
from baselith.core.plugins.interface import Plugin
from tests.plugin_host import HEADER, SAMPLE, PluginHost

pytestmark = [pytest.mark.unit]


def _init(statement: str) -> str:
    """The sample plugin, running ``statement`` first in ``initialize``."""
    return (
        SAMPLE
        + f"""
    async def initialize(self, config):
        {statement}
        await super().initialize(config)
"""
    )


#: Case -> (plugin source, fragment of the error the host reports).
FAULTS = {
    "hangs": (_init("await asyncio.sleep(3600)"), "did not finish"),
    "exits": (_init("sys.exit(7)"), "SystemExit"),
    "exits-on-import": ("import sys\nsys.exit(7)\n" + SAMPLE, "SystemExit"),
    "awaits-a-cancelled-task": (
        _init("t = asyncio.ensure_future(asyncio.sleep(9)); t.cancel(); await t"),
        "CancelledError",
    ),
    "raises": (_init("raise ValueError('boom')"), "boom"),
}


@pytest.mark.parametrize("fault", list(FAULTS))
def test_a_faulty_plugin_fails_alone(plugin_host: PluginHost, fault: str) -> None:
    source, reason = FAULTS[fault]
    plugin_host.add("faulty", source)
    plugin_host.add("healthy")

    started = time.monotonic()
    plugin_host.start(BASELITH_PLUGIN_INIT_TIMEOUT="0.5")

    assert time.monotonic() - started < 20
    assert plugin_host.state("faulty") == "failed"
    assert reason in plugin_host.info("faulty")["lifecycle_metadata"]["error"]
    assert plugin_host.get("/api/faulty/ping").status_code == 503
    assert plugin_host.state("healthy") == "active"
    assert plugin_host.get("/api/healthy/ping").status_code == 200


def test_an_exit_while_registering_the_app_hook_is_contained(
    plugin_host: PluginHost,
) -> None:
    source = (
        SAMPLE
        + """
    @classmethod
    def setup_app_middleware(cls, app):
        sys.exit(7)
"""
    )
    plugin_host.add("faulty", source)
    plugin_host.add("healthy")
    plugin_host.start()
    assert plugin_host.get("/api/healthy/ping").status_code == 200


def test_a_failed_activation_leaves_nothing_running(plugin_host: PluginHost) -> None:
    """``failed`` means no background task and no registered component."""
    source = (
        HEADER
        + """
class HalfPlugin(Plugin):
    def get_intent_patterns(self):
        return [{"name": "half_intent", "patterns": ["zzz"]}]

    def get_routers(self):
        return [object()]
"""
    )
    plugin_host.add("half", source)
    plugin_host.start()
    registry = plugin_host.app.state.plugin_registry
    assert plugin_host.state("half") == "failed"
    assert registry.get("half") is None
    assert registry.get_registered_flow_handler("half_intent") is None


def test_a_half_mounted_plugin_leaves_no_route_behind(plugin_host: PluginHost) -> None:
    """Its first route would otherwise answer for the corrected version."""
    plugin_host.add("half", SAMPLE.replace("[router]", "[router, object()]"))
    plugin_host.start()
    assert plugin_host.state("half") == "failed"

    plugin_host.write_source("half", SAMPLE.replace('"v1"', '"v2"'))
    result = plugin_host.post("half", "reload")
    assert (result["success"], result["restart_required"]) == (True, False)
    assert plugin_host.get("/api/half/ping").json()["version"] == "v2"


def test_background_tasks_of_a_timed_out_initialize_are_cancelled(
    plugin_host: PluginHost,
) -> None:
    source = (
        HEADER
        + """
class SpawningPlugin(Plugin):
    async def initialize(self, config):
        from baselith.core.di import ServiceRegistry
        from baselith.core.plugins import PluginRegistry

        registry = ServiceRegistry.get(PluginRegistry)
        registry.spawn_task("spawning", asyncio.sleep(3600))
        await asyncio.sleep(3600)
"""
    )
    plugin_host.add("spawning", source)
    plugin_host.start(BASELITH_PLUGIN_INIT_TIMEOUT="0.3")
    assert plugin_host.state("spawning") == "failed"
    registry = plugin_host.app.state.plugin_registry
    assert registry.get_plugin_task_count("spawning") == 0


def test_a_cancelled_activation_can_be_retried(plugin_host: PluginHost) -> None:
    """A caller that gives up does not leave the plugin in ``initializing``."""
    import asyncio

    plugin_host.add("slow", _init("await asyncio.sleep(0.4)"))
    plugin_host.start(PLUGIN_AUTO_LOAD="false")
    controller = plugin_host.app.state.hot_reload_controller

    async def give_up() -> None:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(controller.enable_plugin("slow"), 0.05)

    plugin_host.run(give_up)
    assert plugin_host.state("slow") == "failed"
    assert plugin_host.post("slow", "enable")["success"] is True


class TestInitializePlugin:
    """The bounded ``initialize`` every load path shares."""

    class _Plugin(Plugin):
        # No manifest beside this file: the name ``initialize`` is bound to.
        metadata = SimpleNamespace(name="sample")  # type: ignore[assignment]

        def __init__(self, outcome: BaseException | None = None) -> None:
            super().__init__()
            self._outcome = outcome

        async def initialize(self, config: dict[str, object]) -> None:
            if self._outcome is not None:
                raise self._outcome
            self._initialized = True

    async def test_a_timeout_of_the_plugin_itself_is_not_renamed(self) -> None:
        with pytest.raises(TimeoutError, match="upstream"):
            await initialize_plugin(self._Plugin(TimeoutError("upstream")), {})

    async def test_an_exit_becomes_a_plugin_error(self) -> None:
        with pytest.raises(PluginInitError, match=r"SystemExit\(3\)"):
            await initialize_plugin(self._Plugin(SystemExit(3)), {})

    async def test_a_keyboard_interrupt_still_stops_the_process(self) -> None:
        with pytest.raises(KeyboardInterrupt):
            await initialize_plugin(self._Plugin(KeyboardInterrupt()), {})

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, DEFAULT_INIT_TIMEOUT_SECONDS),
            ("", DEFAULT_INIT_TIMEOUT_SECONDS),
            ("2.5", 2.5),
            ("0", None),
            ("-1", DEFAULT_INIT_TIMEOUT_SECONDS),
            ("nan", DEFAULT_INIT_TIMEOUT_SECONDS),
            ("soon", DEFAULT_INIT_TIMEOUT_SECONDS),
        ],
    )
    def test_reading_the_timeout(
        self, monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float | None
    ) -> None:
        name = "BASELITH_PLUGIN_INIT_TIMEOUT"
        if raw is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, raw)
        assert get_init_timeout_seconds() == expected
