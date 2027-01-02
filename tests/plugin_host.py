"""``plugin_host``: the real application, booted around sample plugins.

The fixture writes plugins under ``tmp_path``, boots ``create_app()`` through
its real lifespan with only those plugins enabled, and drives them over HTTP.
Use it for anything that depends on the plugin lifecycle as the host runs it
(activation, disable, reload, load gates), which a hand-wired registry does not
reproduce::

    def test_route(plugin_host):
        plugin_host.add("demo", config={"colour": "red"})
        plugin_host.start()
        assert plugin_host.get("/api/demo/ping").json()["config"]["colour"] == "red"

Exposed to every test under ``tests/unit/`` by its conftest. Elsewhere, import
it into the suite's conftest: ``from tests.plugin_host import plugin_host``.
"""

from __future__ import annotations

import sys
import textwrap
from collections.abc import Awaitable, Callable, Iterator
from functools import partial
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from pydantic_settings import BaseSettings

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

ADMIN_KEY = "plugin-host-admin-key-0123456789abcdef"

#: Common imports for a plugin module built from a body.
HEADER = """
import asyncio
import sys
from fastapi import APIRouter, WebSocket
from baselith.core.plugins import Plugin

VERSION = "v1"
"""

#: A plugin with one route, ``GET /api/<name>/ping``, that reports which
#: instance, code version and configuration answered.
SAMPLE = (
    HEADER
    + """
class SamplePlugin(Plugin):
    def get_routers(self):
        router = APIRouter()

        @router.get("/ping")
        async def ping():
            return {
                "version": VERSION,
                "config": self._config,
                "initialized": self._initialized,
            }

        return [router]
"""
)


class PluginHost:
    """Sample plugins on disk plus the application that runs them."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.plugins_dir = root / "plugins"
        self.plugins_dir.mkdir()
        (root / "configs").mkdir()
        self._monkeypatch = monkeypatch
        self._config: dict[str, dict[str, Any]] = {}
        self._client: TestClient | None = None

    # -- plugins on disk ----------------------------------------------------

    def add(
        self,
        name: str,
        source: str = SAMPLE,
        *,
        manifest: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        dotenv: str = "",
        directory: str | None = None,
    ) -> Path:
        """Write a plugin and enable it in ``configs/plugins.yaml``.

        Args:
            name: Manifest name.
            source: Content of ``plugin.py``.
            manifest: Extra manifest keys.
            config: The plugin's block in ``plugins.yaml``.
            dotenv: Content of the plugin's ``.env``, when not empty.
            directory: Directory name, when it differs from ``name``.

        Returns:
            The plugin directory.
        """
        plugin_dir = self.plugins_dir / (directory or name)
        plugin_dir.mkdir()
        declared = {"name": name, "version": "1.0.0", **(manifest or {})}
        (plugin_dir / "manifest.yaml").write_text(
            yaml.safe_dump(declared), encoding="utf-8"
        )
        self.write_source(plugin_dir.name, source)
        if dotenv:
            (plugin_dir / ".env").write_text(dotenv, encoding="utf-8")
        self.configure(plugin_dir.name, **(config or {}))
        return plugin_dir

    def write_source(self, directory: str, source: str) -> None:
        """Write (or replace) the ``plugin.py`` of a plugin directory."""
        path = self.plugins_dir / directory / "plugin.py"
        path.write_text(textwrap.dedent(source), encoding="utf-8")

    def configure(self, key: str, **values: Any) -> None:
        """Write the block ``key`` of ``plugins.yaml`` (enabled by default)."""
        self._config[key] = {"enabled": True, **values}
        (self.root / "configs" / "plugins.yaml").write_text(
            yaml.safe_dump(self._config), encoding="utf-8"
        )

    # -- the running application --------------------------------------------

    def start(self, **env: str) -> TestClient:
        """Boot the application through its lifespan, with ``env`` set."""
        from fastapi.testclient import TestClient

        from baselith.core.api.factory import create_app

        for key, value in env.items():
            self._monkeypatch.setenv(key, value)
        client = TestClient(create_app(), raise_server_exceptions=False)
        client.__enter__()
        self._client = client
        return client

    def stop(self) -> None:
        """Run the lifespan shutdown. Safe to call more than once."""
        client, self._client = self._client, None
        if client is not None:
            client.__exit__(None, None, None)

    @property
    def client(self) -> TestClient:
        """The client of the running application."""
        assert self._client is not None, "call plugin_host.start() first"
        return self._client

    @property
    def app(self) -> Any:
        """The running FastAPI application."""
        return self.client.app

    def get(self, path: str) -> Any:
        """``GET`` as an anonymous caller."""
        return self.client.get(path)

    def admin(self, method: str, path: str, **kwargs: Any) -> Any:
        """A request with the admin key, as a management client sends it."""
        return self.client.request(
            method, path, headers={"X-API-Key": ADMIN_KEY}, **kwargs
        )

    def post(self, name: str, action: str, body: Any = None) -> dict[str, Any]:
        """``POST /api/plugins/<name>/<action>``; no body unless one is given."""
        kwargs = {} if body is None else {"json": body}
        response = self.admin("POST", f"/api/plugins/{name}/{action}", **kwargs)
        assert response.status_code == 200, response.text
        result: dict[str, Any] = response.json()
        return result

    def info(self, name: str) -> dict[str, Any]:
        """``GET /api/plugins/<name>``."""
        response = self.admin("GET", f"/api/plugins/{name}")
        assert response.status_code == 200, response.text
        result: dict[str, Any] = response.json()
        return result

    def state(self, name: str) -> str | None:
        """The lifecycle state the host reports for a plugin."""
        state = self.app.state.lifecycle_manager.get_state(name)
        return state.value if state is not None else None

    def run(self, call: Callable[..., Awaitable[Any]], *args: Any, **kw: Any) -> Any:
        """Await ``call(*args, **kw)`` on the application's event loop."""
        portal = self.client.portal
        assert portal is not None
        return portal.call(partial(call, *args, **kw))


@pytest.fixture
def plugin_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[PluginHost]:
    """A :class:`PluginHost` with no plugins, not yet started."""
    import baselith.core.auth.manager as auth_manager
    import baselith.core.chat.service as chat_service
    import baselith.core.middleware.security as security
    import baselith.core.orchestration.checkpoint_factory as checkpoint_factory
    import baselith.core.plugins.api as plugins_api
    import baselith.core.plugins.exporters.router as backstage
    import baselith.core.plugins.metrics as plugin_metrics
    from baselith.core.observability.logging import ensure_configured
    from baselith.core.plugins.guards import uninstall_plugin_guards

    # The first boot of a process replaces the root log handlers, ``caplog``'s
    # included. Done here, pytest puts its own back before the test runs.
    ensure_configured()
    root = tmp_path / "host"
    root.mkdir()
    monkeypatch.chdir(root)
    for name in ("PLUGIN_CONFIG_PATH", "PLUGIN_AUTO_LOAD", "API_KEYS_ADMIN_FILE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "APP_ENV": "development",
        "POSTGRES_ENABLED": "false",
        "CACHE_BACKEND": "memory",
        # The discard port: a boot never reaches the developer's own Redis.
        "CACHE_REDIS_URL": "redis://127.0.0.1:9/0",
        "QUEUE_REDIS_URL": "redis://127.0.0.1:9/0",
        "GRAPH_DB_ENABLED": "false",
        "PLUGIN_PLUGINS_PATH": str(root / "plugins"),
        "API_KEYS_ADMIN": ADMIN_KEY,
        "BASELITH_DISABLE_PLUGIN_ENTRY_POINTS": "true",
    }.items():
        monkeypatch.setenv(name, value)
    # Process-wide singletons the boot fills: start empty, restore afterwards.
    for module, attribute in (
        *_loaded_settings(),
        (auth_manager, "_auth_manager"),
        (security, "_security_manager"),
        (chat_service, "_chat_service"),
        (plugins_api, "_controller"),
        (plugin_metrics, "_metrics_collector"),
        (backstage, "_provider"),
        (backstage, "_registry"),
    ):
        monkeypatch.setattr(module, attribute, None)
    # The checkpoint store too: one an earlier test resolved for Postgres would
    # be used here, where Postgres is off.
    monkeypatch.setattr(checkpoint_factory, "_store", None)
    monkeypatch.setattr(checkpoint_factory, "_resolved", False)
    monkeypatch.setattr(checkpoint_factory, "_initialized", False)
    modules_before = set(sys.modules)

    host = PluginHost(root, monkeypatch)
    try:
        yield host
    finally:
        host.stop()
        # The settings this boot read; monkeypatch then restores earlier ones.
        for module, attribute in _loaded_settings():
            setattr(module, attribute, None)
        uninstall_plugin_guards()
        _forget_plugin_modules(modules_before, root / "plugins")


def _loaded_settings() -> list[tuple[ModuleType, str]]:
    """The module attributes that cache a settings object read from the environment."""
    return [
        (module, name)
        for module_name, module in list(sys.modules.items())
        if module_name.startswith("baselith.core.config")
        for name, value in list(vars(module).items())
        if name.startswith("_") and isinstance(value, BaseSettings)
    ]


def _forget_plugin_modules(modules_before: set[str], plugins_dir: Path) -> None:
    """Drop the sample plugins from the import state of the process."""
    names = {entry.name for entry in plugins_dir.iterdir()}
    for module_name in set(sys.modules) - modules_before:
        if module_name.startswith("baselith.plugins."):
            if module_name.split(".")[2] in names:
                del sys.modules[module_name]
    package = sys.modules.get("baselith.plugins")
    for name in names:
        if package is not None and name in vars(package):
            delattr(package, name)


__all__ = ["ADMIN_KEY", "HEADER", "SAMPLE", "PluginHost", "plugin_host"]
