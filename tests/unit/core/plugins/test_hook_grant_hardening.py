"""The tool-hook grant: transient failures, refusal TTL, forgetting, key match, signature."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from baselith.core.orchestration.hooks import (
    HookArgsGrant,
    ToolHookEvent,
    ToolHookRegistry,
)
from baselith.core.plugins.hook_grants import (
    HookGrantSubject,
    hook_defined_by,
    resolve_hook_args_grant,
    set_hook_plugin_lookup,
)
from baselith.core.plugins.integrity import compute_plugin_hash

pytestmark = [pytest.mark.unit]


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def _views(registry: ToolHookRegistry, n: int = 1) -> list[Any]:
    seen: list[Any] = []

    async def observe(event: ToolHookEvent) -> None:
        seen.append(event.args_view)

    remove = registry.register("pre", "*", observe, wants_args=True, owner="g")
    for _ in range(n):
        await registry.dispatch_pre(ToolHookEvent(tool_name="t"), args={"q": 1})
    remove()
    return seen


# --- C: the registry cache -----------------------------------------------------


def test_refusal_is_cached_only_for_its_ttl() -> None:
    from baselith.core.orchestration.hook_grant_cache import GRANT_REFUSAL_TTL_SECONDS

    clock = _Clock()
    answers = [HookArgsGrant(False, "no"), HookArgsGrant(True, "yes")]
    asked: list[str] = []

    def grant(owner: str) -> HookArgsGrant:
        asked.append(owner)
        return answers[min(len(asked) - 1, 1)]

    registry = ToolHookRegistry(args_grant=grant, clock=clock)
    assert asyncio.run(_views(registry, 2)) == [None, None]
    assert len(asked) == 1
    clock.now += GRANT_REFUSAL_TTL_SECONDS + 1
    assert asyncio.run(_views(registry))[0] is not None
    clock.now += 10_000
    asyncio.run(_views(registry))
    assert len(asked) == 2  # a positive grant stays cached


def test_undecided_is_reasked_at_most_every_window() -> None:
    from baselith.core.orchestration.hook_grant_cache import UNDECIDED_RETRY_SECONDS

    clock = _Clock()
    asked: list[str] = []

    def grant(owner: str) -> None:
        asked.append(owner)
        return None

    registry = ToolHookRegistry(args_grant=grant, clock=clock)
    asyncio.run(_views(registry, 5))
    assert len(asked) == 1
    clock.now += UNDECIDED_RETRY_SECONDS + 0.1
    asyncio.run(_views(registry))
    assert len(asked) == 2


def test_undecided_tracking_is_bounded() -> None:
    from baselith.core.orchestration.hook_grant_cache import MAX_TRACKED_OWNERS

    registry = ToolHookRegistry(args_grant=lambda owner: None)

    async def many() -> None:
        async def observe(event: ToolHookEvent) -> None:
            return None

        for i in range(MAX_TRACKED_OWNERS + 50):
            remove = registry.register(
                "pre", "*", observe, wants_args=True, owner=f"o{i}"
            )
            await registry.dispatch_pre(ToolHookEvent(tool_name="t"), args={})
            remove()

    asyncio.run(many())
    assert registry.tracked_grant_owners() <= MAX_TRACKED_OWNERS


def test_forget_grant_reverifies() -> None:
    asked: list[str] = []

    def grant(owner: str) -> bool:
        asked.append(owner)
        return True

    registry = ToolHookRegistry(args_grant=grant)
    asyncio.run(_views(registry))
    registry.forget_grant("g")
    asyncio.run(_views(registry))
    assert asked == ["g", "g"]


async def test_unregistering_a_plugin_forgets_its_grant(monkeypatch) -> None:
    from baselith.core.orchestration import hooks as hooks_module
    from baselith.core.plugins.registry import PluginRegistry

    forgotten: list[str] = []

    class _Registry:
        def forget_grant(self, owner: str) -> None:
            forgotten.append(owner)

    monkeypatch.setattr(hooks_module, "_default_registry", _Registry())

    class _Plugin:
        class metadata:
            name = "g"

        async def shutdown(self) -> None:
            return None

    registry = PluginRegistry()
    registry._plugins["g"] = _Plugin()  # type: ignore[assignment]
    await registry.unregister("g")
    assert forgotten == ["g"]


# --- C/D/E: the resolver -------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_lookup():
    set_hook_plugin_lookup(None)
    yield
    set_hook_plugin_lookup(None)


@pytest.fixture
def plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    for name in (
        "PLUGIN_CONFIG_PATH",
        "BASELITH_PLUGIN_TRUST_STORE",
        "BASELITH_PLUGIN_TRUST_ROOTS",
        "BASELITH_REQUIRE_PLUGIN_SIGNATURES",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "plugins" / "guard"
    directory.mkdir(parents=True)
    (directory / "plugin.py").write_text("async def hook(event):\n    return None\n")
    (directory / "manifest.yaml").write_text("name: guard\nversion: 0.1.0\n")
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs" / "plugins.yaml").write_text(
        "guard:\n  grants: [tool_hooks.args]\n"
    )
    state: dict[str, Any] = {
        "name": "guard",
        "system": True,
        "tool_hooks": ("args",),
        "integrity_sha256": compute_plugin_hash(directory),
        "directory": directory,
        "signature_ed25519": None,
    }
    set_hook_plugin_lookup(
        lambda name: HookGrantSubject(**state) if name == state["name"] else None
    )
    return {"state": state, "root": tmp_path, "directory": directory}


def test_raising_lookup_is_undecided() -> None:
    def broken(name: str) -> HookGrantSubject:
        raise RuntimeError("registry gone")

    set_hook_plugin_lookup(broken)
    assert resolve_hook_args_grant("guard") is None


def test_unreadable_operator_config_is_undecided(plugin) -> None:
    (plugin["root"] / "configs" / "plugins.yaml").write_text("guard: [unclosed\n")
    assert resolve_hook_args_grant("guard") is None


def test_missing_operator_config_is_a_refusal(plugin) -> None:
    (plugin["root"] / "configs" / "plugins.yaml").unlink()
    grant = resolve_hook_args_grant("guard")
    assert grant is not None and grant.granted is False


@pytest.mark.parametrize("config_key", ["guard_x", "guard-x", "plugins"])
def test_grant_key_must_be_the_registry_name(plugin, config_key) -> None:
    # A plugin registered as "guard-x" in the directory "guard": only a block
    # named exactly "guard-x" grants it.
    plugin["state"]["name"] = "guard-x"
    (plugin["root"] / "configs" / "plugins.yaml").write_text(
        f"guard:\n  grants: [tool_hooks.args]\n{config_key}:\n  grants: []\n"
    )
    grant = resolve_hook_args_grant("guard-x")
    assert grant is not None and grant.granted is False


def test_alias_key_does_not_grant(plugin) -> None:
    plugin["state"]["name"] = "guard_x"
    (plugin["root"] / "configs" / "plugins.yaml").write_text(
        "guard-x:\n  grants: [tool_hooks.args]\n"
    )
    grant = resolve_hook_args_grant("guard_x")
    assert grant is not None and grant.granted is False


def test_content_hash_reason_names_what_was_verified(plugin) -> None:
    grant = resolve_hook_args_grant("guard")
    assert grant is not None and grant.granted is True
    assert "content hash" in grant.reason


def _trust(monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    from baselith.core.plugins.signing import generate_keypair_hex

    private_hex, public_hex = generate_keypair_hex()
    monkeypatch.setenv("BASELITH_PLUGIN_TRUST_ROOTS", public_hex)
    return private_hex, public_hex


def test_trust_roots_require_a_trusted_signature(plugin, monkeypatch) -> None:
    _trust(monkeypatch)
    grant = resolve_hook_args_grant("guard")
    assert grant is not None and grant.granted is False
    assert "trusted signature" in grant.reason


def test_valid_trusted_signature_grants(plugin, monkeypatch) -> None:
    from baselith.core.plugins.signing import sign_plugin_hash

    private_hex, _ = _trust(monkeypatch)
    plugin["state"]["signature_ed25519"] = sign_plugin_hash(
        plugin["state"]["integrity_sha256"], private_hex
    )
    grant = resolve_hook_args_grant("guard")
    assert grant is not None and grant.granted is True
    assert "trusted signature" in grant.reason


def test_signature_by_an_untrusted_key_refuses(plugin, monkeypatch) -> None:
    from baselith.core.plugins.signing import generate_keypair_hex, sign_plugin_hash

    _trust(monkeypatch)
    other_private, _ = generate_keypair_hex()
    plugin["state"]["signature_ed25519"] = sign_plugin_hash(
        plugin["state"]["integrity_sha256"], other_private
    )
    grant = resolve_hook_args_grant("guard")
    assert grant is not None and grant.granted is False


# --- binding cannot be borrowed through class attributes -----------------------


def test_binding_ignores_code_and_func_class_attributes(plugin) -> None:
    namespace: dict[str, Any] = {}
    source = plugin["directory"] / "plugin.py"
    exec(compile(source.read_text(), str(source), "exec"), namespace)
    genuine = namespace["hook"]

    class Forged:
        __code__ = genuine.__code__

        async def __call__(self, event: Any) -> None:
            return None

    class FuncAttr:
        __func__ = genuine

        async def __call__(self, event: Any) -> None:
            return None

    assert hook_defined_by("guard", genuine) is True
    assert hook_defined_by("guard", Forged()) is False
    assert hook_defined_by("guard", FuncAttr()) is False
