"""Tests for plugin load-time admission gates (version compat + config schema)."""

import pytest

from baselith.core.plugins.config_validation import (
    is_config_enforcement_enabled,
    validate_plugin_config,
)
from baselith.core.plugins.interface import Plugin, PluginMetadata
from baselith.core.plugins.load_gates import (
    GateStage,
    GateViolation,
    compat_gate,
    config_gate,
    is_config_gate_enforced,
    resolve_gate_stage,
)
from baselith.core.plugins.version import (
    check_plugin_compatibility,
    is_compat_enforcement_enabled,
)


class _FakePlugin(Plugin):
    """Plugin stub with injectable metadata and config schema."""

    def __init__(self, metadata: PluginMetadata, schema: dict | None = None):
        super().__init__()
        self._metadata = metadata
        self._schema = schema or {}

    @property
    def metadata(self) -> PluginMetadata:  # type: ignore[override]
        return self._metadata

    def get_config_schema(self) -> dict:
        return self._schema


def _md(**kwargs) -> PluginMetadata:
    base = {"name": "p", "version": "1.0.0"}
    base.update(kwargs)
    return PluginMetadata(**base)


class TestCheckPluginCompatibility:
    def test_no_constraints_is_compatible(self):
        assert check_plugin_compatibility(core_version="0.10.0") == []

    def test_min_core_too_high(self):
        problems = check_plugin_compatibility(
            core_version="0.10.0", min_core_version="0.11.0"
        )
        assert len(problems) == 1
        assert "requires core" in problems[0]

    def test_max_core_too_low(self):
        problems = check_plugin_compatibility(
            core_version="2.0.0", max_core_version="1.0.0"
        )
        assert len(problems) == 1

    def test_core_within_bounds(self):
        assert (
            check_plugin_compatibility(
                core_version="1.5.0",
                min_core_version="1.0.0",
                max_core_version="2.0.0",
            )
            == []
        )

    def test_missing_plugin_dependency(self):
        problems = check_plugin_compatibility(
            core_version="1.0.0",
            plugin_dependencies={"browser_agent": ">=0.1.0"},
            available_versions={},
        )
        assert "missing plugin dependency" in problems[0]

    def test_dependency_version_unsatisfied(self):
        problems = check_plugin_compatibility(
            core_version="1.0.0",
            plugin_dependencies={"browser_agent": ">=0.2.0"},
            available_versions={"browser_agent": "0.1.0"},
        )
        assert "does not satisfy" in problems[0]

    def test_dependency_satisfied(self):
        assert (
            check_plugin_compatibility(
                core_version="1.0.0",
                plugin_dependencies={"browser_agent": ">=0.1.0"},
                available_versions={"browser_agent": "0.1.0"},
            )
            == []
        )


class TestValidatePluginConfig:
    def test_empty_schema_is_noop(self):
        assert validate_plugin_config({}, {"anything": 1}) == []
        assert validate_plugin_config(None, None) == []

    def test_valid_config(self):
        schema = {
            "type": "object",
            "properties": {"port": {"type": "integer"}},
            "required": ["port"],
        }
        assert validate_plugin_config(schema, {"port": 8080}) == []

    def test_missing_required_field(self):
        schema = {
            "type": "object",
            "properties": {"port": {"type": "integer"}},
            "required": ["port"],
        }
        problems = validate_plugin_config(schema, {})
        assert len(problems) == 1
        assert "port" in problems[0]

    def test_wrong_type(self):
        schema = {"type": "object", "properties": {"port": {"type": "integer"}}}
        problems = validate_plugin_config(schema, {"port": "not-an-int"})
        assert len(problems) == 1
        assert "port" in problems[0] and "integer" in problems[0]

    @pytest.mark.parametrize(
        "rule",
        [
            {"type": "integer"},
            {"type": "string", "minLength": 40},
            {"enum": ["a", "b"]},
            {"anyOf": [{"type": "integer"}, {"type": "null"}]},
        ],
    )
    def test_the_rejected_value_is_not_repeated(self, rule):
        """The problems are logged and served by the admin API."""
        schema = {"type": "object", "properties": {"api_key": rule}}
        [problem] = validate_plugin_config(schema, {"api_key": "sk-secret"})
        assert "api_key" in problem
        assert "sk-secret" not in problem

    def test_required_names_the_field_and_not_its_siblings(self):
        schema = {"type": "object", "required": ["url"], "additionalProperties": False}
        problems = validate_plugin_config(schema, {"api_key": "sk-secret"})
        assert len(problems) == 2
        assert "sk-secret" not in " ".join(problems)

    def test_invalid_schema_reported(self):
        problems = validate_plugin_config({"type": "not-a-real-type"}, {})
        assert len(problems) == 1
        assert "invalid config schema" in problems[0]


class TestCompatGate:
    def test_compatible_passes(self):
        plugin = _FakePlugin(_md())
        assert compat_gate(plugin, {}) is True

    def test_incompatible_skipped_by_default(self, monkeypatch):
        """Fail-closed: an unsatisfied ``min_core_version`` refuses the plugin."""
        monkeypatch.delenv("BASELITH_ENFORCE_PLUGIN_COMPAT", raising=False)
        plugin = _FakePlugin(_md(min_core_version="999.0.0"))
        assert compat_gate(plugin, {}) is False
        assert is_compat_enforcement_enabled() is True

    def test_incompatible_skipped_when_enforced(self, monkeypatch):
        monkeypatch.setenv("BASELITH_ENFORCE_PLUGIN_COMPAT", "true")
        plugin = _FakePlugin(_md(min_core_version="999.0.0"))
        assert compat_gate(plugin, {}) is False
        assert is_compat_enforcement_enabled() is True

    def test_explicit_downgrade_flag_restores_warn_only(self, monkeypatch):
        monkeypatch.setenv("BASELITH_ENFORCE_PLUGIN_COMPAT", "false")
        plugin = _FakePlugin(_md(min_core_version="999.0.0"))
        assert compat_gate(plugin, {}) is True
        assert is_compat_enforcement_enabled() is False

    def test_missing_plugin_dependency_is_fatal_by_default(self, monkeypatch):
        monkeypatch.delenv("BASELITH_ENFORCE_PLUGIN_COMPAT", raising=False)
        plugin = _FakePlugin(_md(plugin_dependencies={"other": ">=1.0.0"}))
        assert compat_gate(plugin, {}) is False


class TestConfigGate:
    def test_valid_config_passes(self):
        schema = {
            "type": "object",
            "properties": {"x": {"type": "integer"}},
            "required": ["x"],
        }
        plugin = _FakePlugin(_md(), schema=schema)
        assert config_gate(plugin, {"x": 1}) is True

    def test_invalid_skipped_by_default(self, monkeypatch):
        """Fail-closed: a config that violates the declared schema is refused."""
        monkeypatch.delenv("BASELITH_ENFORCE_PLUGIN_CONFIG", raising=False)
        schema = {"type": "object", "required": ["x"]}
        plugin = _FakePlugin(_md(), schema=schema)
        assert config_gate(plugin, {}) is False
        assert is_config_gate_enforced() is True

    def test_invalid_skipped_when_enforced(self, monkeypatch):
        monkeypatch.setenv("BASELITH_ENFORCE_PLUGIN_CONFIG", "true")
        schema = {"type": "object", "required": ["x"]}
        plugin = _FakePlugin(_md(), schema=schema)
        assert config_gate(plugin, {}) is False
        assert is_config_enforcement_enabled() is True

    def test_explicit_downgrade_flag_restores_warn_only(self, monkeypatch):
        monkeypatch.setenv("BASELITH_ENFORCE_PLUGIN_CONFIG", "false")
        schema = {"type": "object", "required": ["x"]}
        plugin = _FakePlugin(_md(), schema=schema)
        assert config_gate(plugin, {}) is True
        assert is_config_gate_enforced() is False

    def test_broken_schema_hook_does_not_block(self):
        class _Broken(_FakePlugin):
            def get_config_schema(self):
                raise RuntimeError("boom")

        plugin = _Broken(_md())
        assert config_gate(plugin, {}) is True


class TestOneSwitchOneAnswer:
    """``BASELITH_ENFORCE_PLUGIN_CONFIG`` means one thing.

    ``config_validation.is_config_enforcement_enabled`` (legacy, opt-in) and
    ``load_gates.is_config_gate_enforced`` (fail-closed) read the same variable
    and answered differently for an unset environment, so the honest answer to
    "is plugin config enforced here?" depended on which function the reader
    happened to call. Both now return the fail-closed reading.
    """

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (None, True),
            ("", True),
            ("true", True),
            ("1", True),
            ("false", False),
            ("0", False),
            ("no", False),
            ("off", False),
            ("  OFF  ", False),
        ],
    )
    def test_both_readings_agree(self, monkeypatch, value, expected):
        if value is None:
            monkeypatch.delenv("BASELITH_ENFORCE_PLUGIN_CONFIG", raising=False)
        else:
            monkeypatch.setenv("BASELITH_ENFORCE_PLUGIN_CONFIG", value)

        assert is_config_enforcement_enabled() is expected
        assert is_config_gate_enforced() is expected

    def test_the_legacy_name_is_fail_closed_on_an_unset_environment(self, monkeypatch):
        monkeypatch.delenv("BASELITH_ENFORCE_PLUGIN_CONFIG", raising=False)
        assert is_config_enforcement_enabled() is True


class TestStage:
    """``BASELITH_PLUGIN_LOAD_GATES``: report a violation, or refuse for it."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, GateStage.WARN),
            ("", GateStage.WARN),
            ("warn", GateStage.WARN),
            ("typo", GateStage.WARN),
            (" ENFORCE ", GateStage.ENFORCE),
            ("true", GateStage.ENFORCE),
        ],
    )
    def test_reading_the_setting(self, monkeypatch, raw, expected):
        if raw is None:
            monkeypatch.delenv("BASELITH_PLUGIN_LOAD_GATES", raising=False)
        else:
            monkeypatch.setenv("BASELITH_PLUGIN_LOAD_GATES", raw)
        assert resolve_gate_stage() is expected

    @pytest.mark.parametrize("stage", list(GateStage))
    def test_the_stage_decides_and_the_violation_is_collected(self, monkeypatch, stage):
        monkeypatch.delenv("BASELITH_ENFORCE_PLUGIN_COMPAT", raising=False)
        found: list[GateViolation] = []
        plugin = _FakePlugin(_md(min_core_version="999.0.0"))
        allowed = compat_gate(plugin, None, stage=stage, violations=found)
        assert allowed is (stage is GateStage.WARN)
        assert [(v.gate, v.refused) for v in found] == [("compat", not allowed)]

    def test_dependencies_are_left_to_a_caller_that_passes_no_versions(self):
        plugin = _FakePlugin(_md(plugin_dependencies={"absent": ">=1.0.0"}))
        assert compat_gate(plugin, None) is True
        assert compat_gate(plugin, {}) is False

    def test_the_host_key_is_ignored_unless_the_schema_declares_it(self):
        closed = {"type": "object", "additionalProperties": False}
        assert config_gate(_FakePlugin(_md(), closed), {"enabled": True}) is True
        declared = {"type": "object", "properties": {"enabled": {"type": "string"}}}
        assert config_gate(_FakePlugin(_md(), declared), {"enabled": True}) is False
