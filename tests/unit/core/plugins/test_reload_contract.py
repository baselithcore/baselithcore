"""What ``enable`` and ``reload`` do with the configuration and the routes."""

from __future__ import annotations

from typing import Any

import pytest

from tests.plugin_host import HEADER, SAMPLE, PluginHost

pytestmark = [pytest.mark.unit]


def _live_config(host: PluginHost, name: str) -> dict[str, Any]:
    """The configuration the running instance was initialised with."""
    plugin = host.app.state.lifecycle_manager.get_plugin_instance(name)
    return {k: v for k, v in plugin._config.items() if k != "enabled"}


class TestConfiguration:
    @pytest.mark.parametrize("body", [None, {}, {"config": None}])
    @pytest.mark.parametrize("action", ["enable", "reload"])
    def test_without_a_config_the_file_is_used(
        self, plugin_host: PluginHost, action: str, body: dict[str, Any] | None
    ) -> None:
        plugin_host.add("demo", config={"colour": "red"})
        plugin_host.start()
        if action == "enable":
            plugin_host.post("demo", "disable")

        assert plugin_host.post("demo", action, body)["success"] is True
        assert _live_config(plugin_host, "demo") == {"colour": "red"}

    def test_reload_all_uses_the_file(self, plugin_host: PluginHost) -> None:
        plugin_host.add("one", config={"colour": "red"})
        plugin_host.add("two", config={"colour": "blue"})
        plugin_host.start()

        response = plugin_host.admin("POST", "/api/plugins/reload-all")
        assert response.json()["results"] == {"one": True, "two": True}
        assert _live_config(plugin_host, "one") == {"colour": "red"}
        assert _live_config(plugin_host, "two") == {"colour": "blue"}

    @pytest.mark.parametrize("config", [{"colour": "green"}, {}])
    def test_an_explicit_config_wins(
        self, plugin_host: PluginHost, config: dict[str, Any]
    ) -> None:
        plugin_host.add("demo", config={"colour": "red"})
        plugin_host.start()
        plugin_host.post("demo", "reload", {"config": config})
        assert _live_config(plugin_host, "demo") == config

    def test_an_edit_of_the_file_is_picked_up(self, plugin_host: PluginHost) -> None:
        plugin_host.add("demo", config={"colour": "red"})
        plugin_host.start()
        plugin_host.configure("demo", colour="green")
        plugin_host.post("demo", "reload")
        assert _live_config(plugin_host, "demo") == {"colour": "green"}

    def test_an_unreadable_file_keeps_the_boot_configuration(
        self, plugin_host: PluginHost
    ) -> None:
        plugin_host.add("demo", config={"colour": "red"})
        plugin_host.start()
        (plugin_host.root / "configs" / "plugins.yaml").write_text("demo: [unclosed")
        plugin_host.post("demo", "reload")
        assert _live_config(plugin_host, "demo") == {"colour": "red"}

    @pytest.mark.parametrize("enabled", [True, False])
    def test_the_block_may_be_keyed_by_the_directory(
        self, plugin_host: PluginHost, enabled: bool
    ) -> None:
        plugin_host.add(
            "my-demo",
            directory="my_demo",
            config={"colour": "red", "enabled": enabled},
        )
        plugin_host.add("other")
        plugin_host.start()
        if enabled:
            plugin_host.post("my-demo", "disable")
        assert plugin_host.post("my-demo", "enable")["success"] is True
        assert _live_config(plugin_host, "my-demo") == {"colour": "red"}

    @pytest.mark.parametrize("config", [{}, {"colour": "red"}])
    @pytest.mark.parametrize("action", ["enable", "reload"])
    def test_the_dotenv_of_the_plugin_survives(
        self, plugin_host: PluginHost, action: str, config: dict[str, Any]
    ) -> None:
        plugin_host.add("demo", config=config, dotenv="TOKEN_NAME=abc\n")
        plugin_host.start()
        expected = {**config, "token_name": "abc"}
        assert _live_config(plugin_host, "demo") == expected
        if action == "enable":
            plugin_host.post("demo", "disable")
        plugin_host.post("demo", action)
        assert _live_config(plugin_host, "demo") == expected


class TestRestartRequired:
    def test_reload_reports_routes_that_still_run_the_old_code(
        self, plugin_host: PluginHost
    ) -> None:
        plugin_host.add("demo")
        plugin_host.start()
        plugin_host.write_source("demo", SAMPLE.replace('"v1"', '"v2"'))

        result = plugin_host.post("demo", "reload")
        assert result["success"] is True
        assert result["state"] == "active"
        assert result["restart_required"] is True
        assert "restart" in result["message"]
        assert "successfully" not in result["message"]
        # The reason for the flag: the router cannot be replaced.
        assert plugin_host.get("/api/demo/ping").json()["version"] == "v1"
        assert plugin_host.info("demo")["restart_required"] is True

    def test_reload_all_names_the_plugins_that_need_a_restart(
        self, plugin_host: PluginHost
    ) -> None:
        plugin_host.add("routed")
        plugin_host.add("headless", HEADER + "\nclass P(Plugin):\n    pass\n")
        plugin_host.start()
        body = plugin_host.admin("POST", "/api/plugins/reload-all").json()
        assert body["results"] == {"routed": True, "headless": True}
        assert body["restart_required"] == ["routed"]

    def test_a_plugin_without_routes_reloads_completely(
        self, plugin_host: PluginHost
    ) -> None:
        source = (
            HEADER
            + """
class FlowPlugin(Plugin):
    def get_intent_patterns(self):
        return [{"name": "demo_intent", "patterns": ["zzz"]}]

    def get_flow_handlers(self):
        return {"demo_intent": self.answer}

    async def answer(self, query, context):
        return {"response": f"{VERSION} initialized={self._initialized}"}
"""
        )
        plugin_host.add("demo", source)
        plugin_host.start()
        from baselith.core.orchestration.orchestrator import Orchestrator

        orchestrator = Orchestrator(
            plugin_registry=plugin_host.app.state.plugin_registry
        )
        plugin_host.write_source("demo", source.replace('"v1"', '"v2"'))

        result = plugin_host.post("demo", "reload")
        assert result["restart_required"] is False
        assert "successfully" in result["message"]
        # An orchestrator built before the reload runs the new handler.
        answer = plugin_host.run(orchestrator.process, "hi", {}, "demo_intent")
        assert answer["response"] == "v2 initialized=True"

    def test_disable_and_enable_need_no_restart(self, plugin_host: PluginHost) -> None:
        plugin_host.add("demo")
        plugin_host.start()
        assert plugin_host.post("demo", "disable")["restart_required"] is False
        assert plugin_host.post("demo", "enable")["restart_required"] is False
        assert plugin_host.info("demo")["restart_required"] is False

    def test_disable_reports_app_middleware_that_stays(
        self, plugin_host: PluginHost
    ) -> None:
        source = (
            SAMPLE
            + """
    @classmethod
    def setup_app_middleware(cls, app):
        app.add_middleware(PassThrough)


class PassThrough:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)
"""
        )
        plugin_host.add("demo", source)
        plugin_host.start()
        result = plugin_host.post("demo", "disable")
        assert result["success"] is True
        assert result["restart_required"] is True
        assert "middleware" in result["message"]


def test_a_failed_reload_stops_serving_and_recovers(plugin_host: PluginHost) -> None:
    plugin_host.add("demo")
    plugin_host.start()
    plugin_host.write_source("demo", "raise RuntimeError('broken edit')\n")

    result = plugin_host.post("demo", "reload")
    assert (result["success"], result["state"]) == (False, "failed")
    assert "broken edit" in plugin_host.info("demo")["lifecycle_metadata"]["error"]
    # The first instance is shut down: its routes do not answer for it.
    assert plugin_host.get("/api/demo/ping").status_code == 503

    plugin_host.write_source("demo", SAMPLE)
    assert plugin_host.post("demo", "reload")["success"] is True
    assert plugin_host.get("/api/demo/ping").status_code == 200
