"""The ``runtime:`` block of a manifest: a plugin may ask for less, never for more."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.bootstrap.plugin_host import _manifest_on_disk
from baselith.core.context import plugin_scope
from baselith.core.orchestration.budget_context import (
    activate_budget,
    deactivate_budget,
)
from baselith.core.orchestration.limits import LoopBudget, LoopLimits
from baselith.core.orchestration.mixins._agent_attribution import dispatch_attribution
from baselith.core.orchestration.run_policy import RunPolicyError
from baselith.core.orchestration.run_policy_gate import hold_to_policy
from baselith.core.orchestration.run_policy_scope import effective_run_policy
from baselith.core.plugins._metadata import PluginMetadata
from baselith.core.plugins.access import ToolNotPermittedError, check_tool_permitted
from baselith.core.plugins.guards import install_plugin_guards, uninstall_plugin_guards
from baselith.core.plugins.manifest_model import ManifestValidationError
from tests.unit.core.orchestration._run_policy_support import (
    SECURE,
    SUPERVISED,
    clean_levels,
    deployment,
)

pytestmark = pytest.mark.unit

MANIFEST = """\
name: notes
version: 1.0.0
description: d
"""
RUNTIME = """\
runtime:
  max_tool_calls: 4
  autonomy: supervised
  denied_tools: [wipe]
"""


@pytest.fixture(autouse=True)
def _guards() -> Iterator[None]:
    with clean_levels():
        yield
        uninstall_plugin_guards()


def _plugin(root: Path, extra: str) -> PluginMetadata:
    root.mkdir(exist_ok=True)
    manifest = root / "manifest.yaml"
    manifest.write_text(MANIFEST + extra, encoding="utf-8")
    return PluginMetadata.from_file(manifest)


def _registry(metadata: PluginMetadata | None) -> Any:
    plugin = None if metadata is None else SimpleNamespace(metadata=metadata)
    return SimpleNamespace(get=lambda name: plugin if name == "notes" else None)


def test_a_manifest_without_one_reads_and_writes_as_before(tmp_path: Path) -> None:
    metadata = _plugin(tmp_path, "")
    assert metadata.runtime is None
    assert "runtime" not in metadata.to_dict()


def test_it_is_written_back_as_it_was_given(tmp_path: Path) -> None:
    metadata = _plugin(tmp_path, RUNTIME)
    assert metadata.to_dict()["runtime"] == {
        "max_tool_calls": 4,
        "autonomy": "supervised",
        "denied_tools": ["wipe"],
    }


@pytest.mark.parametrize(
    "block",
    [
        "runtime:\n  max_toolcalls: 4\n",
        "runtime:\n  autonomy: full\n",
        "runtime:\n  max_iterations: 0\n",
        "runtime: fast\n",
    ],
)
def test_a_mistyped_block_refuses_the_manifest(tmp_path: Path, block: str) -> None:
    with pytest.raises(ManifestValidationError, match="runtime"):
        _plugin(tmp_path, block)


def test_it_holds_for_the_plugin_at_work(tmp_path: Path) -> None:
    install_plugin_guards(_registry(_plugin(tmp_path, RUNTIME)))
    assert not effective_run_policy().restricts_tools
    with plugin_scope("notes"):
        held = effective_run_policy()
        with pytest.raises(RunPolicyError):
            hold_to_policy({}, "wipe", "read_only")
    assert (held.limits.max_tool_calls, held.autonomy) == (4, SUPERVISED)
    with plugin_scope("other"):
        assert not effective_run_policy().restricts_tools


def test_it_holds_where_the_plugin_is_not_started(tmp_path: Path) -> None:
    """A worker that keeps the plugin out still runs the jobs it queued."""
    _plugin(tmp_path / "notes", RUNTIME)
    loader = SimpleNamespace(discover_plugins=lambda: [tmp_path / "notes"])
    on_disk = _manifest_on_disk(loader)
    install_plugin_guards(
        _registry(None),
        lambda name: on_disk(name).permissions,
        lambda name: on_disk(name).runtime,
    )
    with plugin_scope("notes"):
        assert effective_run_policy().denied_tools == {"wipe"}
    with plugin_scope("gone"), deployment(SECURE):
        assert effective_run_policy().allowed_tools == frozenset()


def test_its_caps_reach_the_budget_when_its_handler_is_dispatched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The budget is made before anyone knows which plugin will answer."""
    monkeypatch.setattr(
        "baselith.core.orchestration.mixins._agent_attribution.intent_owner",
        lambda _orchestrator, _intent: "notes",
    )
    install_plugin_guards(_registry(_plugin(tmp_path, RUNTIME)))
    budget = LoopBudget(limits=LoopLimits())
    token = activate_budget(budget)
    try:
        with dispatch_attribution(object(), "take_note"):
            assert budget.limits.max_tool_calls == 4
            assert budget.limits.max_iterations == 25
    finally:
        deactivate_budget(token)


def test_the_secure_profile_enforces_permissions_that_were_turned_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BASELITH_PLUGIN_PERMISSIONS", "off")
    declared = "permissions:\n  tools: [search]\n"
    install_plugin_guards(_registry(_plugin(tmp_path, declared)))
    with plugin_scope("notes"):
        check_tool_permitted("charge_card")
        with deployment(SECURE), pytest.raises(ToolNotPermittedError):
            check_tool_permitted("charge_card")
