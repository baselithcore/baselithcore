"""A generated skill never replaces a skill a plugin ships under the same name."""

from __future__ import annotations

from pathlib import Path

from baselith.core.plugins.registry import PluginRegistry
from baselith.core.plugins.skills_service import SkillService

SKILL = "---\nname: deploy\ndescription: {who} deploy\n---\n\n{who} body\n"


def _skill(root: Path, who: str) -> Path:
    directory = root / "deploy"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(SKILL.format(who=who), encoding="utf-8")
    return root


def _registry(tmp_path: Path, plugin: str, label: str) -> PluginRegistry:
    registry = PluginRegistry()
    plugin_dir = tmp_path / plugin
    _skill(plugin_dir / "skills", "plugin")
    registry._plugin_directories[plugin] = plugin_dir
    registry._plugins[plugin] = object()  # type: ignore[assignment]
    registry.register_skill_root(label, _skill(tmp_path / "managed", "managed"))
    return registry


def test_a_managed_root_that_sorts_first_does_not_shadow_a_plugin_skill(
    tmp_path: Path,
) -> None:
    registry = _registry(tmp_path, plugin="zeta", label="managed")

    (card,) = SkillService(registry).catalog()

    assert card.plugin == "zeta"
    assert card.description == "plugin deploy"


def test_the_registry_lists_plugin_roots_before_extra_roots(tmp_path: Path) -> None:
    registry = _registry(tmp_path, plugin="zeta", label="alpha")

    assert list(registry.get_all_skill_roots()) == ["zeta", "alpha"]
    assert registry.extra_skill_root_labels() == frozenset({"alpha"})


def test_the_losing_duplicate_is_logged_not_served(tmp_path: Path, caplog) -> None:
    import logging

    registry = _registry(tmp_path, plugin="zeta", label="managed")

    with caplog.at_level(logging.WARNING):
        SkillService(registry).catalog()

    assert any(
        "Duplicate skill name 'deploy'" in r.getMessage() for r in caplog.records
    )


def test_an_extra_root_given_to_the_service_still_loses_to_a_plugin(
    tmp_path: Path,
) -> None:
    class _Plain:
        def get_all_skill_roots(self) -> dict[str, Path]:
            return {"zeta": _skill(tmp_path / "zeta", "plugin")}

    service = SkillService(
        _Plain(),  # type: ignore[arg-type]
        extra_roots=[("alpha", _skill(tmp_path / "alpha", "managed"))],
    )

    (card,) = service.catalog()

    assert card.plugin == "zeta"


def test_a_managed_skill_with_its_own_name_is_still_served(tmp_path: Path) -> None:
    registry = _registry(tmp_path, plugin="zeta", label="managed")
    other = tmp_path / "managed" / "other"
    other.mkdir()
    (other / "SKILL.md").write_text(
        "---\nname: other\ndescription: managed other\n---\n\nbody\n", encoding="utf-8"
    )

    names = {card.name: card.plugin for card in SkillService(registry).catalog()}

    assert names == {"deploy": "zeta", "other": "managed"}


def test_a_registry_without_the_lookup_still_works(tmp_path: Path) -> None:
    class _Plain:
        def get_all_skill_roots(self) -> dict[str, Path]:
            return {"b": _skill(tmp_path / "b", "plugin")}

    (card,) = SkillService(_Plain()).catalog()  # type: ignore[arg-type]

    assert card.plugin == "b"
