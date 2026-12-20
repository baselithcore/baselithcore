"""``MCP_SERVERS`` is mounted at app startup, and only when it is set.

The helper is imported by the lifespan only on a non-empty setting (the startup
module count is budgeted), mounts through ``mount_configured_servers``, keeps
the pool on ``app.state`` and in the published slot the reasoning handler
reads, and closes it on shutdown. The last two tests boot the real lifespan in
a fresh interpreter: one proves the default boot is untouched, one that a
configured boot mounts.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import baselith.core.config.mcp as mcp_config_module
from baselith.core.api import _mcp_startup, _shutdown
from baselith.core.config.mcp import MCPConfig
from baselith.core.mcp.declarative import get_mounted_pool, set_mounted_pool
from baselith.core.mcp.pool import MCPConnectionPool

REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(autouse=True)
def _clean_slot() -> Iterator[None]:
    set_mounted_pool(None)
    yield
    set_mounted_pool(None)


def _app() -> Any:
    return SimpleNamespace(state=SimpleNamespace())


def _configure(monkeypatch: pytest.MonkeyPatch, servers: dict[str, Any]) -> None:
    monkeypatch.setattr(
        mcp_config_module, "_mcp_config", MCPConfig(MCP_SERVERS=servers)
    )


_ONE_SERVER = {"weather": {"url": "https://w.example.com/mcp"}}


class TestStart:
    async def test_empty_setting_does_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, {})
        app = _app()
        await _mcp_startup.start_mcp_servers(app)
        assert vars(app.state) == {}
        assert get_mounted_pool() is None

    async def test_mounts_into_a_pool_kept_on_app_state(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, _ONE_SERVER)
        seen: dict[str, Any] = {}

        async def fake_mount(pool: Any, config: Any = None) -> dict[str, list[str]]:
            seen["pool"], seen["config"] = pool, config
            return {"weather": ["get_forecast"]}

        monkeypatch.setattr(
            "baselith.core.mcp.declarative.mount_configured_servers", fake_mount
        )
        app = _app()
        await _mcp_startup.start_mcp_servers(app)

        assert isinstance(app.state.mcp_pool, MCPConnectionPool)
        assert app.state.mcp_pool is seen["pool"] is get_mounted_pool()
        assert "weather" in seen["config"].mcp_servers
        assert app.state.mcp_mounted == {"weather": ["get_forecast"]}

    async def test_a_mount_that_raises_never_aborts_the_boot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, _ONE_SERVER)
        monkeypatch.setattr(
            "baselith.core.mcp.declarative.mount_configured_servers",
            AsyncMock(side_effect=RuntimeError("boom")),
        )
        app = _app()
        await _mcp_startup.start_mcp_servers(app)  # must not raise
        assert app.state.mcp_mounted == {}

    async def test_a_slow_server_does_not_hold_the_boot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, _ONE_SERVER)
        monkeypatch.setattr(_mcp_startup, "BOOT_WAIT_SECONDS", 0.05)
        release = asyncio.Event()

        async def slow_mount(pool: Any, config: Any = None) -> dict[str, list[str]]:
            await release.wait()
            return {"weather": ["t"]}

        monkeypatch.setattr(
            "baselith.core.mcp.declarative.mount_configured_servers", slow_mount
        )
        app = _app()
        await _mcp_startup.start_mcp_servers(app)

        assert not app.state.mcp_mount_task.done()
        assert app.state.mcp_mounted == {}
        release.set()
        await app.state.mcp_mount_task  # it finishes in the background
        assert app.state.mcp_mounted == {"weather": ["t"]}


class TestStop:
    async def test_without_a_start_it_is_a_no_op(self) -> None:
        await _mcp_startup.stop_mcp_servers(_app())

    async def test_closes_the_pool_and_withdraws_it(self) -> None:
        pool = SimpleNamespace(close_all=AsyncMock())
        set_mounted_pool(pool)  # type: ignore[arg-type]
        app = _app()
        app.state.mcp_pool = pool
        app.state.mcp_mount_task = None

        await _mcp_startup.stop_mcp_servers(app)

        pool.close_all.assert_awaited_once()
        assert app.state.mcp_pool is None
        assert get_mounted_pool() is None

    async def test_a_mount_still_running_is_cancelled_first(self) -> None:
        pool = SimpleNamespace(close_all=AsyncMock())
        gate = asyncio.Event()

        async def hang() -> None:
            await gate.wait()

        app = _app()
        app.state.mcp_pool = pool
        app.state.mcp_mount_task = asyncio.create_task(hang())

        await _mcp_startup.stop_mcp_servers(app)

        assert app.state.mcp_mount_task is None
        pool.close_all.assert_awaited_once()

    async def test_a_pool_that_fails_to_close_is_logged_not_raised(self) -> None:
        pool = SimpleNamespace(close_all=AsyncMock(side_effect=RuntimeError("x")))
        app = _app()
        app.state.mcp_pool = pool
        await _mcp_startup.stop_mcp_servers(app)
        assert app.state.mcp_pool is None

    async def test_does_not_withdraw_a_pool_it_does_not_own(self) -> None:
        mine = SimpleNamespace(close_all=AsyncMock())
        other = SimpleNamespace(close_all=AsyncMock())
        set_mounted_pool(other)  # type: ignore[arg-type]
        app = _app()
        app.state.mcp_pool = mine

        await _mcp_startup.stop_mcp_servers(app)

        assert get_mounted_pool() is other


class TestShutdownStep:
    def test_it_runs_before_the_pools_it_may_use_are_drained(self) -> None:
        names = [s.name for s in _shutdown.build_shutdown_steps(_app(), set())]
        assert names.index("mcp_servers") > names.index("orchestrator_drain")
        assert names.index("mcp_servers") < names.index("plugins")
        assert names.index("mcp_servers") < names.index("db_pool")

    async def test_nothing_is_imported_or_called_when_nothing_was_mounted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stop = AsyncMock()
        monkeypatch.setattr(_mcp_startup, "stop_mcp_servers", stop)
        await _shutdown._stop_mcp_servers(_app())
        stop.assert_not_awaited()

    async def test_it_stops_what_was_mounted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stop = AsyncMock()
        monkeypatch.setattr(_mcp_startup, "stop_mcp_servers", stop)
        app = _app()
        app.state.mcp_pool = object()
        await _shutdown._stop_mcp_servers(app)
        stop.assert_awaited_once_with(app)


_BOOT_PROBE = """
import asyncio
import sys

from baselith.core.api.factory import create_app
from baselith.core.api.lifespan import lifespan

app = create_app()


async def main() -> None:
    async with lifespan(app):
        print(
            "PROBE-RESULT "
            + str("baselith.core.api._mcp_startup" in sys.modules)
            + " "
            + str(getattr(app.state, "mcp_pool", None) is not None)
            + " "
            + str(sorted(getattr(app.state, "mcp_mounted", {})))
        )
    print("PROBE-AFTER " + str(getattr(app.state, "mcp_pool", "unset")))


asyncio.run(main())
"""


def _boot(tmp_path: Path, extra: dict[str, str]) -> list[str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(
            ("LLM_", "SENTRY_", "POSTGRES_", "CACHE_", "PROMETHEUS_", "AUTH_", "MCP_")
        )
    }
    env.update(
        {
            "PYTHONPATH": str(REPO_ROOT),
            "AUTH_REQUIRED": "false",
            "LLM_PROVIDER": "ollama",
            "POSTGRES_ENABLED": "false",
            "CACHE_REDIS_URL": "",
            "TELEMETRY_ENABLED": "false",
            "SENTRY_DSN": "",
            "PLUGIN_AUTO_LOAD": "false",
            **extra,
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", _BOOT_PROBE],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
        timeout=110,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return [ln for ln in result.stdout.splitlines() if ln.startswith("PROBE-")]


@pytest.mark.slow
def test_default_boot_does_not_load_the_helper(tmp_path: Path) -> None:
    lines = _boot(tmp_path, {})
    assert lines[0] == "PROBE-RESULT False False []"


@pytest.mark.slow
def test_a_configured_boot_mounts_and_shutdown_withdraws(tmp_path: Path) -> None:
    # The command is not on the allowlist, so the server is refused (fail-closed,
    # logged) and the pool is still created and later closed: no process starts.
    lines = _boot(
        tmp_path,
        {"MCP_SERVERS": '{"ghost": {"command": "definitely-not-allowlisted"}}'},
    )
    assert lines[0] == "PROBE-RESULT True True []"
    assert lines[1] == "PROBE-AFTER None"
