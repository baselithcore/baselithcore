"""``git clone`` and ``pip install`` run with a scrubbed environment.

``pip install <dir>`` executes the cloned tree's build backend, third-party code
that must not inherit the ``.env`` secrets this process exported. The variables
pip and git genuinely need (``PATH``, ``HOME``, proxy and CA settings, ``PIP_*``)
still reach them.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from baselith.core.marketplace.installer import InstallStatus, PluginInstaller
from baselith.core.marketplace.models import MarketplacePlugin

SECRETS = {
    "SECRET_KEY": "sk-top-secret",
    "DB_PASSWORD": "hunter2",
    "OPENAI_API_KEY": "sk-openai",
    "ANTHROPIC_API_KEY": "sk-ant",
    "PLUGIN_UPDATE_GITHUB_TOKEN": "ghp_x",
}
NEEDED = {
    "HTTPS_PROXY": "http://proxy:3128",
    "SSL_CERT_FILE": "/etc/ssl/ca.pem",
    "REQUESTS_CA_BUNDLE": "/etc/ssl/ca.pem",
    "PIP_INDEX_URL": "https://pypi.internal/simple",
}


class _Proc:
    returncode = 0

    async def communicate(self) -> tuple[bytes, bytes]:
        return b"", b""

    async def wait(self) -> int:
        return 0


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[dict[str, Any]]:
    """Record every child process the installer starts; ``git clone`` makes the tree."""
    calls: list[dict[str, Any]] = []

    async def fake_exec(*argv: str, **kwargs: Any) -> _Proc:
        calls.append({"argv": argv, **kwargs})
        if argv[0] == "git":
            dest = Path(argv[-1])
            dest.mkdir(parents=True)
            (dest / "pyproject.toml").write_text("[project]\nname='demo'\n")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(
        PluginInstaller, "_verify_integrity_pre_install", lambda self, dest: True
    )
    for name, value in {**SECRETS, **NEEDED}.items():
        monkeypatch.setenv(name, value)
    # The plugin config is a process-wide singleton, so an env var is read once
    # and a test that ran earlier decides the directory: patch the resolver.
    monkeypatch.setattr(
        "baselith.core.marketplace.installer.plugin_install_root",
        lambda config: tmp_path / "plugins",
    )
    return calls


def _plugin() -> MarketplacePlugin:
    return MarketplacePlugin(
        id="acme.demo",
        name="demo",
        version="1.0.0",
        git_url="https://example.com/acme/demo.git",
    )


async def test_clone_and_pip_children_get_no_secret(
    spawned: list[dict[str, Any]],
) -> None:
    result = await PluginInstaller().install(_plugin())
    assert result.status == InstallStatus.SUCCESS, result.error
    assert spawned[0]["argv"][0] == "git"
    assert any("pip" in c["argv"] for c in spawned)
    for call in spawned:
        env = call["env"]
        assert env is not None, f"{call['argv'][:3]} inherited the full environment"
        for name in SECRETS:
            assert name not in env, (name, call["argv"][:3])


async def test_clone_and_pip_children_keep_what_installs_need(
    spawned: list[dict[str, Any]],
) -> None:
    await PluginInstaller().install(_plugin())
    for call in spawned:
        env = call["env"]
        assert "PATH" in env
        for name, value in NEEDED.items():
            assert env[name] == value, (name, call["argv"][:3])


async def test_uninstall_pip_child_is_scrubbed_too(
    spawned: list[dict[str, Any]], tmp_path: Path
) -> None:
    installer = PluginInstaller()
    await installer.install(_plugin())
    spawned.clear()
    assert await installer.uninstall("demo") is True
    (call,) = spawned
    assert "uninstall" in call["argv"]
    assert all(name not in call["env"] for name in SECRETS)
