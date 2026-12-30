"""Synthetic parent packages must behave like really-imported ones.

``ensure_parent_packages`` registers ``plugins`` / ``plugins.<name>`` in
``sys.modules`` by hand. Python's own import machinery also binds the child on
its parent package, and anything resolving a dotted path by attribute walk —
``monkeypatch.setattr("plugins.<name>.<mod>.<attr>", ...)`` above all — depends
on that binding. Without it a test that patches a plugin symbol fails with
``module 'plugins' has no attribute '<name>'`` whenever some earlier test
already triggered the synthetic registration.
"""

from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path

import pytest

from baselith.core.plugins._module_paths import ensure_parent_packages


@pytest.fixture
def plugin_tree(tmp_path: Path) -> Path:
    plugin_dir = tmp_path / "plugins" / "sample_plugin"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "__init__.py").write_text("VALUE = 'from-init'\n")
    return plugin_dir


@pytest.fixture(autouse=True)
def _restore_sys_modules():
    saved = {
        name: sys.modules.get(name)
        for name in ("baselith.plugins", "baselith.plugins.sample_plugin")
    }
    saved_attr = getattr(sys.modules.get("baselith.plugins"), "sample_plugin", None)
    yield
    for name, module in saved.items():
        if module is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = module
    parent = sys.modules.get("baselith.plugins")
    if parent is not None:
        if saved_attr is None:
            parent.__dict__.pop("sample_plugin", None)
        else:
            parent.sample_plugin = saved_attr


def test_child_is_bound_on_the_parent_package(plugin_tree: Path) -> None:
    ensure_parent_packages("sample_plugin", plugin_tree)

    parent = sys.modules["baselith.plugins"]
    assert parent.sample_plugin is sys.modules["baselith.plugins.sample_plugin"]


def test_attribute_walk_resolves_the_dotted_path(plugin_tree: Path) -> None:
    """The shape `monkeypatch.setattr` uses to resolve a dotted target."""
    ensure_parent_packages("sample_plugin", plugin_tree)

    found: types.ModuleType = sys.modules["baselith.plugins"]
    for part in ("sample_plugin",):
        found = getattr(found, part)
    assert found.VALUE == "from-init"


def test_existing_parent_is_not_replaced(plugin_tree: Path) -> None:
    """A real, already-imported ``plugins`` package keeps its identity."""
    sentinel = types.ModuleType("baselith.plugins")
    sentinel.__path__ = [str(plugin_tree.parent)]
    sentinel.MARKER = "original"  # type: ignore[attr-defined]
    sys.modules["baselith.plugins"] = sentinel

    ensure_parent_packages("sample_plugin", plugin_tree)

    assert sys.modules["baselith.plugins"] is sentinel
    assert sentinel.MARKER == "original"  # type: ignore[attr-defined]
    assert sentinel.sample_plugin is sys.modules["baselith.plugins.sample_plugin"]  # type: ignore[attr-defined]


def test_loading_from_another_directory_first_keeps_the_bundled_plugins(
    plugin_tree: Path,
) -> None:
    """In a fresh process: here some earlier test has imported the real package.

    A stand-in package that only knew the other directory hid every bundled
    plugin and the core shims pointing at them.
    """
    script = f"""
import importlib, pathlib, sys
from baselith.core.plugins._module_paths import ensure_parent_packages
assert "baselith.plugins" not in sys.modules
ensure_parent_packages("sample_plugin", pathlib.Path({str(plugin_tree)!r}))
import baselith.plugins.goals
import baselith.core.doc_sources.web
from baselith.plugins.sample_plugin import VALUE
assert VALUE == "from-init"
assert sys.modules["baselith.plugins"].__file__
"""
    done = subprocess.run(
        [sys.executable, "-B", "-c", script], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr[-2000:]


def test_a_core_without_bundled_plugins_gets_a_stand_in(
    plugin_tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(name: str) -> types.ModuleType:
        raise ModuleNotFoundError(f"No module named {name!r}", name=name)

    monkeypatch.delitem(sys.modules, "baselith.plugins", raising=False)
    monkeypatch.setattr(
        "baselith.core.plugins._module_paths.importlib.import_module", missing
    )

    ensure_parent_packages("sample_plugin", plugin_tree)

    assert list(sys.modules["baselith.plugins"].__path__) == [str(plugin_tree.parent)]
