"""Who may read tool-hook argument views: every condition, and only all of them."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.plugins.hook_grants import (
    HookGrantSubject,
    hook_defined_by,
    is_hook_args_granted,
    registry_hook_lookup,
    resolve_hook_args_grant,
    set_hook_plugin_lookup,
)
from baselith.core.plugins.integrity import compute_plugin_hash
from baselith.core.plugins.permissions import parse_permissions

pytestmark = [pytest.mark.unit]

_GUARD_SOURCE = "async def guard_hook(event):\n    return None\n"


@pytest.fixture(autouse=True)
def _no_lookup():
    set_hook_plugin_lookup(None)
    yield
    set_hook_plugin_lookup(None)


@pytest.fixture
def plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A signed system plugin and an operator config that grants it."""
    for name in (
        "PLUGIN_CONFIG_PATH",
        "BASELITH_SKIP_INTEGRITY_CHECK",
        "BASELITH_PLUGIN_TRUST_STORE",
        "BASELITH_PLUGIN_TRUST_ROOTS",
        "BASELITH_REQUIRE_PLUGIN_SIGNATURES",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "plugins" / "guard"
    directory.mkdir(parents=True)
    (directory / "plugin.py").write_text(_GUARD_SOURCE)
    (directory / "manifest.yaml").write_text("name: guard\nversion: 0.1.0\n")
    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "plugins.yaml").write_text(
        "guard:\n  enabled: true\n  grants: [tool_hooks.args]\n"
    )
    state: dict[str, Any] = {
        "name": "guard",
        "system": True,
        "tool_hooks": ("args",),
        "integrity_sha256": compute_plugin_hash(directory),
        "directory": directory,
    }

    def install() -> None:
        set_hook_plugin_lookup(
            lambda name: HookGrantSubject(**state) if name == "guard" else None
        )

    state_holder = {"state": state, "install": install, "configs": configs}
    install()
    return state_holder


def test_all_conditions_grant(plugin) -> None:
    grant = resolve_hook_args_grant("guard")
    assert grant is not None and grant.granted is True
    assert is_hook_args_granted("guard") is True


def test_no_lookup_installed_is_undecided(plugin) -> None:
    set_hook_plugin_lookup(None)
    assert resolve_hook_args_grant("guard") is None
    assert is_hook_args_granted("guard") is False


def test_unknown_plugin_is_undecided(plugin) -> None:
    assert resolve_hook_args_grant("someone") is None


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("system", False, "not a system plugin"),
        ("tool_hooks", (), "permissions.tool_hooks"),
        ("integrity_sha256", None, "no content hash"),
    ],
)
def test_each_manifest_condition_alone_refuses(plugin, field, value, reason) -> None:
    plugin["state"][field] = value
    grant = resolve_hook_args_grant("guard")
    assert grant is not None and grant.granted is False
    assert reason in grant.reason


def test_tampered_plugin_refuses(plugin) -> None:
    (plugin["state"]["directory"] / "plugin.py").write_text("print('changed')\n")
    grant = resolve_hook_args_grant("guard")
    assert grant is not None and grant.granted is False
    assert "content hash" in grant.reason


def test_missing_operator_grant_refuses(plugin) -> None:
    (plugin["configs"] / "plugins.yaml").write_text("guard:\n  enabled: true\n")
    grant = resolve_hook_args_grant("guard")
    assert grant is not None and grant.granted is False
    assert "configs/plugins.yaml" in grant.reason


def test_skip_integrity_flag_does_not_grant(plugin, monkeypatch) -> None:
    monkeypatch.setenv("BASELITH_SKIP_INTEGRITY_CHECK", "true")
    monkeypatch.delenv("APP_ENV", raising=False)
    state = plugin["state"]
    (state["directory"] / "plugin.py").write_text("print('changed')\n")
    from baselith.core.plugins.integrity import verify_plugin_integrity

    # The flag would wave the tampered tree through a non-strict check...
    assert verify_plugin_integrity(state["directory"], state["integrity_sha256"])
    # ...and still produces no grant.
    grant = resolve_hook_args_grant("guard")
    assert grant is not None and grant.granted is False


def test_manifest_model_accepts_tool_hooks(tmp_path: Path) -> None:
    from baselith.core.plugins._metadata import PluginMetadata

    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(
        "name: guard\nversion: 0.1.0\nsystem: true\n"
        "permissions:\n  tool_hooks: [args]\n"
    )
    metadata = PluginMetadata.from_file(manifest)
    assert metadata.system is True
    assert metadata.permissions.tool_hooks == ("args",)
    assert metadata.to_dict()["permissions"]["tool_hooks"] == ["args"]


def test_broken_lookup_is_undecided() -> None:
    def broken(name: str) -> HookGrantSubject:
        raise RuntimeError("registry gone")

    set_hook_plugin_lookup(broken)
    assert resolve_hook_args_grant("guard") is None


def test_hook_binding_requires_code_from_the_plugin_tree(plugin) -> None:
    namespace: dict[str, Any] = {}
    source = plugin["state"]["directory"] / "plugin.py"
    exec(compile(_GUARD_SOURCE, str(source), "exec"), namespace)
    assert hook_defined_by("guard", namespace["guard_hook"]) is True

    async def elsewhere(event):
        return None

    assert hook_defined_by("guard", elsewhere) is False


def test_guards_install_and_clear_the_lookup(plugin) -> None:
    from baselith.core.plugins.guards import (
        install_plugin_guards,
        uninstall_plugin_guards,
    )

    state = plugin["state"]
    metadata = SimpleNamespace(
        system=True,
        permissions=parse_permissions({"tool_hooks": ["args"]}),
        integrity_sha256=state["integrity_sha256"],
    )

    class _Registry:
        def get(self, name: str) -> Any:
            return SimpleNamespace(metadata=metadata) if name == "guard" else None

        def get_plugin_directory(self, name: str) -> Path | None:
            return state["directory"] if name == "guard" else None

    set_hook_plugin_lookup(None)
    install_plugin_guards(_Registry())
    try:
        grant = resolve_hook_args_grant("guard")
        assert grant is not None and grant.granted is True
    finally:
        uninstall_plugin_guards()
    assert resolve_hook_args_grant("guard") is None


def test_registry_lookup_reads_metadata() -> None:
    metadata = SimpleNamespace(
        system=True,
        permissions=parse_permissions({"tool_hooks": ["args"]}),
        integrity_sha256="ab" * 32,
    )
    registry = SimpleNamespace(
        get=lambda name: SimpleNamespace(metadata=metadata),
        get_plugin_directory=lambda name: "/tmp/x",
    )
    subject = registry_hook_lookup(registry)("guard")
    assert subject == HookGrantSubject(
        name="guard",
        system=True,
        tool_hooks=("args",),
        integrity_sha256="ab" * 32,
        directory=Path("/tmp/x"),
    )


def test_permissions_parse_and_summarise_tool_hooks() -> None:
    permissions = parse_permissions({"tool_hooks": ["args", 3, " "]})
    assert permissions.tool_hooks == ("args",)
    assert permissions.summary()["tool_hooks"] == ["args"]
    assert parse_permissions(None).tool_hooks == ()
