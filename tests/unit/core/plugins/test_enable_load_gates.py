"""The compatibility and configuration gates on the path the host runs.

Boot, lazy activation, ``enable`` and ``reload`` all end in the hot-reload
controller, so the gates have to apply there. ``BASELITH_PLUGIN_LOAD_GATES``
selects the stage: ``warn`` (default) reports a violation and loads the plugin,
``enforce`` refuses it.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from tests.plugin_host import SAMPLE, PluginHost

pytestmark = [pytest.mark.unit]

SCHEMA = """
    def get_config_schema(self):
        return {
            "type": "object",
            "properties": {"port": {"type": "integer"}},
            "required": ["port"],
            "additionalProperties": False,
        }
"""

#: Plugin name -> what it violates -> a fragment of the reported problem.
BOUNDS = {
    "too-new": ({"min_core_version": "99.0.0"}, "99.0.0"),
    "too-old": ({"max_core_version": "0.1.0"}, "0.1.0"),
}


@pytest.fixture(autouse=True)
def _default_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "BASELITH_PLUGIN_LOAD_GATES",
        "BASELITH_ENFORCE_PLUGIN_COMPAT",
        "BASELITH_ENFORCE_PLUGIN_CONFIG",
    ):
        monkeypatch.delenv(name, raising=False)


def _violations(host: PluginHost, name: str) -> list[dict[str, Any]]:
    metadata = host.info(name)["lifecycle_metadata"]
    found: list[dict[str, Any]] = metadata.get("gate_violations", [])
    return found


def _messages(caplog: pytest.LogCaptureFixture, level: int, name: str) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == level
        and record.name == "baselith.core.plugins.load_gates"
        and name in record.getMessage()
    ]


@pytest.mark.parametrize("name", list(BOUNDS))
def test_incompatible_plugin_is_reported_and_loads_by_default(
    plugin_host: PluginHost, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    manifest, bound = BOUNDS[name]
    plugin_host.add(name, manifest=manifest)
    with caplog.at_level(logging.WARNING):
        plugin_host.start()

    assert plugin_host.state(name) == "active"
    assert plugin_host.get(f"/api/{name}/ping").status_code == 200
    [warning] = _messages(caplog, logging.WARNING, name)
    assert bound in warning
    assert "refused in a later release" in warning
    assert "BASELITH_PLUGIN_LOAD_GATES=enforce" in warning
    [violation] = _violations(plugin_host, name)
    assert violation["gate"] == "compat"
    assert violation["refused"] is False
    assert bound in violation["problems"][0]


def test_invalid_config_is_reported_and_loads_by_default(
    plugin_host: PluginHost, caplog: pytest.LogCaptureFixture
) -> None:
    plugin_host.add("strict", SAMPLE + SCHEMA, config={"port": "not-a-number"})
    with caplog.at_level(logging.WARNING):
        plugin_host.start()

    assert plugin_host.state("strict") == "active"
    [warning] = _messages(caplog, logging.WARNING, "strict")
    assert "port" in warning and "refused in a later release" in warning
    [violation] = _violations(plugin_host, "strict")
    assert violation["gate"] == "config"
    assert "port" in violation["problems"][0]


def test_a_valid_plugin_reports_nothing(
    plugin_host: PluginHost, caplog: pytest.LogCaptureFixture
) -> None:
    # ``enabled`` and ``worker`` are the host's own keys in the block: a schema
    # that allows no additional property is not violated by them.
    plugin_host.add(
        "strict",
        SAMPLE + SCHEMA,
        manifest={"min_core_version": "1.0.0"},
        config={"port": 80, "worker": False},
    )
    with caplog.at_level(logging.WARNING):
        plugin_host.start()

    assert plugin_host.state("strict") == "active"
    assert _messages(caplog, logging.WARNING, "strict") == []
    assert "gate_violations" not in plugin_host.info("strict")["lifecycle_metadata"]


def test_the_dotenv_counts_only_for_the_fields_the_schema_declares(
    plugin_host: PluginHost,
) -> None:
    """The host merges every ``.env`` key into the config, declared or not."""
    schema = SCHEMA.replace('{"type": "integer"}', '{"type": "string"}')
    plugin_host.add("strict", SAMPLE + schema, dotenv="PORT=80\nSTRICT_TOKEN=abc\n")
    plugin_host.start(BASELITH_PLUGIN_LOAD_GATES="enforce")
    assert plugin_host.state("strict") == "active"

    plugin_host.add("unset", SAMPLE + schema, dotenv="UNSET_TOKEN=abc\n")
    refused = plugin_host.post("unset", "enable")
    assert (refused["success"], refused["state"]) == (False, "failed")


@pytest.mark.parametrize("name", list(BOUNDS))
def test_enforce_refuses_an_incompatible_plugin(
    plugin_host: PluginHost, name: str
) -> None:
    manifest, bound = BOUNDS[name]
    # Importing the plugin would prove it ran: the bounds are read first.
    plugin_host.add(name, "raise RuntimeError('imported')\n" + SAMPLE)
    plugin_host.add("healthy")
    (plugin_host.plugins_dir / name / "manifest.yaml").write_text(
        f"name: {name}\nversion: 1.0.0\n"
        + "".join(f"{key}: '{value}'\n" for key, value in manifest.items()),
        encoding="utf-8",
    )
    plugin_host.start(BASELITH_PLUGIN_LOAD_GATES="enforce")

    assert plugin_host.state(name) == "failed"
    assert plugin_host.get(f"/api/{name}/ping").status_code == 503
    metadata = plugin_host.info(name)["lifecycle_metadata"]
    assert bound in metadata["error"]
    assert metadata["gate_violations"][0]["refused"] is True
    assert plugin_host.state("healthy") == "active"


def test_enforce_refuses_an_invalid_config(plugin_host: PluginHost) -> None:
    plugin_host.add("strict", SAMPLE + SCHEMA, config={"port": "not-a-number"})
    plugin_host.start(BASELITH_PLUGIN_LOAD_GATES="enforce")

    assert plugin_host.state("strict") == "failed"
    assert "port" in plugin_host.info("strict")["lifecycle_metadata"]["error"]
    assert plugin_host.get("/api/strict/ping").status_code == 503


@pytest.mark.parametrize("action", ["enable", "reload"])
def test_enforce_applies_to_operator_actions(
    plugin_host: PluginHost, action: str
) -> None:
    plugin_host.add("strict", SAMPLE + SCHEMA, config={"port": 80})
    plugin_host.start(BASELITH_PLUGIN_LOAD_GATES="enforce")
    assert plugin_host.state("strict") == "active"
    if action == "enable":
        plugin_host.post("strict", "disable")

    refused = plugin_host.post("strict", action, {"config": {"port": "x"}})
    assert refused["success"] is False
    assert refused["state"] == "failed"

    accepted = plugin_host.post("strict", "enable", {"config": {"port": 81}})
    assert accepted["success"] is True
    assert "gate_violations" not in plugin_host.info("strict")["lifecycle_metadata"]


@pytest.mark.parametrize("stage", ["warn", "enforce"])
def test_an_explicit_downgrade_is_honoured_at_every_stage(
    plugin_host: PluginHost, caplog: pytest.LogCaptureFixture, stage: str
) -> None:
    plugin_host.add("too-new", manifest={"min_core_version": "99.0.0"})
    with caplog.at_level(logging.WARNING):
        plugin_host.start(
            BASELITH_PLUGIN_LOAD_GATES=stage, BASELITH_ENFORCE_PLUGIN_COMPAT="false"
        )

    assert plugin_host.state("too-new") == "active"
    [warning] = _messages(caplog, logging.WARNING, "too-new")
    assert "refused in a later release" not in warning
