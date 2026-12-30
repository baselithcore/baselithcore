"""Tests for the example plugin.

Run with: ``python -m pytest --import-mode=importlib baselith/plugins/example-plugin/tests -q``
(``--import-mode=importlib`` because the plugin directory has a hyphen and an
``__init__.py``, which the default import mode cannot walk).

The plugin package is loaded through ``PluginLoader`` (the directory name
contains a hyphen, so it is not importable with a plain ``import`` statement).
``initialize`` is skipped at load time; it does no database work (the pool
opens lazily and the schema is created by ``init_schema`` at deploy time).
"""

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from psycopg.types.json import Jsonb

from baselith.core.context import (
    get_current_tenant_id,
    reset_tenant_context,
    reset_user_context,
    set_tenant_context,
    set_user_context,
)
from baselith.core.plugins import PluginLoader, PluginRegistry

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PLUGINS_ROOT = PLUGIN_DIR.parent


async def _load_plugin():
    registry = PluginRegistry()
    loader = PluginLoader(PLUGINS_ROOT, registry)
    plugin = await loader.load_plugin(PLUGIN_DIR, initialize=False)
    assert plugin is not None
    return plugin


async def test_example_plugin_metadata():
    plugin = await _load_plugin()

    assert plugin.metadata.name == "example-plugin"
    assert plugin.metadata.version
    assert plugin.metadata.description
    assert plugin.metadata.dependencies == []


async def test_example_plugin_initialization():
    plugin = await _load_plugin()
    await plugin.initialize({"test_key": "test_value"})
    assert plugin.is_initialized()
    assert plugin.get_config("test_key") == "test_value"

    await plugin.shutdown()
    assert not plugin.is_initialized()


async def test_example_agent_creation():
    plugin = await _load_plugin()

    agent = plugin.create_agent(service=None)

    assert agent.name == "example-agent"
    assert await agent.handle_request("test query") == (
        "Example agent received: test query"
    )


async def test_example_router_creation():
    plugin = await _load_plugin()

    router = plugin.create_router()

    # The plugin-level prefix (``/api/example-plugin`` by default) is applied by
    # the runtime when the router is mounted; the router itself has none.
    assert router.prefix == ""
    assert "example" in router.tags
    assert {route.path for route in router.routes} >= {"/hello", "/config", "/echo"}


async def test_example_entity_and_relationship_types():
    plugin = await _load_plugin()

    entity_types = plugin.register_entity_types()
    rel_types = plugin.register_relationship_types()

    assert {et["type"] for et in entity_types} == {"example_task", "example_note"}
    assert {rt["type"] for rt in rel_types} == {
        "EXAMPLE_DEPENDS_ON",
        "EXAMPLE_RELATES_TO",
    }


async def test_example_intent_patterns_use_name_key():
    plugin = await _load_plugin()

    intents = plugin.get_intent_patterns()

    assert {i["name"] for i in intents} == {"example_hello", "example_help"}
    assert all(i["patterns"] for i in intents)


async def test_example_flow_handlers_follow_runtime_contract():
    plugin = await _load_plugin()

    handlers = plugin.get_flow_handlers()
    greeting = handlers["example_greeting"]
    complex_task = handlers["example_complex"]

    result = await greeting("hi", {"user_name": "Ada"})
    assert result["response"] == "Hello, Ada! I am the Example Flow Handler."

    result = await complex_task("process", {"item_id": 42})
    assert result["data"] == {"processed": True, "id": 42, "query": "process"}


async def test_plugin_registration():
    registry = PluginRegistry()
    loader = PluginLoader(PLUGINS_ROOT, registry)
    plugin = await loader.load_plugin(PLUGIN_DIR, initialize=False)
    assert plugin is not None

    # The registry refuses plugins that were not initialized first.
    await plugin.initialize({})

    registry.register(plugin)

    assert "example-plugin" in registry
    assert registry.get("example-plugin") is plugin


async def test_initialize_does_no_database_work(monkeypatch: pytest.MonkeyPatch):
    """Serving-process init must not block boot on the database.

    Schema work is deploy-time (``init_schema`` / ``baselith plugin
    schema-init``); the shared pool opens lazily on first use. With PostgreSQL down,
    a schema step in ``initialize`` held boot for a full pool timeout.
    """
    plugin = await _load_plugin()
    persistence = __import__(
        f"{type(plugin).__module__.rsplit('.', 1)[0]}.persistence",
        fromlist=["get_async_cursor", "ensure_schema"],
    )
    cursor = MagicMock()
    ensure_schema = AsyncMock()
    monkeypatch.setattr(persistence, "get_async_cursor", cursor)
    monkeypatch.setattr(persistence, "ensure_schema", ensure_schema)

    await plugin.initialize({})

    cursor.assert_not_called()
    ensure_schema.assert_not_awaited()


async def test_init_schema_creates_the_tables(monkeypatch: pytest.MonkeyPatch):
    plugin = await _load_plugin()
    persistence = __import__(
        f"{type(plugin).__module__.rsplit('.', 1)[0]}.persistence",
        fromlist=["ensure_schema"],
    )
    ensure_schema = AsyncMock()
    monkeypatch.setattr(persistence, "ensure_schema", ensure_schema)

    await plugin.init_schema({})

    ensure_schema.assert_awaited_once()


class _Cursor:
    """Records what the DAO executes; ``fail`` makes every statement raise."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self.fail = fail

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    @property
    def connection(self):
        return self

    def transaction(self):
        return self

    async def execute(self, sql: str, params: tuple = ()) -> None:
        if self.fail:
            raise self.fail
        self.calls.append((" ".join(sql.split()), params))

    async def fetchone(self):
        return (7,)

    async def fetchall(self):
        return []


async def _persistence(monkeypatch: pytest.MonkeyPatch, cursor: _Cursor):
    plugin = await _load_plugin()
    module = __import__(
        f"{type(plugin).__module__.rsplit('.', 1)[0]}.persistence", fromlist=["x"]
    )
    monkeypatch.setattr(module, "get_async_cursor", lambda: cursor)
    monkeypatch.setattr(
        module, "get_storage_config", lambda: SimpleNamespace(postgres_enabled=True)
    )
    return module


async def test_items_are_written_and_read_under_the_callers_tenant(monkeypatch):
    cursor = _Cursor()
    persistence = await _persistence(monkeypatch, cursor)
    token = set_tenant_context("acme")
    try:
        assert await persistence.ExampleDAO.create_item("a", {"k": 1}) == 7
        await persistence.ExampleDAO.get_items()
    finally:
        reset_tenant_context(token)

    (insert, values), (select, scope) = cursor.calls
    assert "tenant_id" in insert and values[:2] == ("acme", "a")
    # A plain dict is refused by psycopg ("cannot adapt type 'dict'").
    assert isinstance(values[2], Jsonb) and values[2].obj == {"k": 1}
    assert select.endswith("WHERE tenant_id = %s") and scope == ("acme",)


async def test_a_failed_schema_step_is_not_reported_as_done(monkeypatch):
    persistence = await _persistence(monkeypatch, _Cursor(OSError("no database")))
    with pytest.raises(OSError, match="no database"):
        await persistence.ensure_schema()


async def test_every_tenant_table_gets_the_isolation_policy(monkeypatch):
    cursor = _Cursor()
    persistence = await _persistence(monkeypatch, cursor)
    await persistence.ensure_schema()

    ddl = " ".join(sql for sql, _ in cursor.calls)
    created = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", ddl))
    assert created == set(persistence.TENANT_TABLES)
    for table in created:
        assert f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" in ddl
        assert f"CREATE POLICY tenant_isolation ON {table}" in ddl


async def test_a_personal_tenancy_binds_the_session_to_the_users_key(monkeypatch):
    """The policy compares the row's key with the session's: they must agree."""
    cursor = _Cursor()
    persistence = await _persistence(monkeypatch, cursor)
    bound: list[str] = []

    def connect():
        bound.append(get_current_tenant_id())
        return cursor

    monkeypatch.setattr(persistence, "get_async_cursor", connect)
    monkeypatch.setattr(persistence, "resolve_plugin_tenant_key", lambda _name: "ada")
    tenant, user = set_tenant_context("acme"), set_user_context("ada")
    try:
        await persistence.ExampleDAO.get_items()
        assert get_current_tenant_id() == "acme"
    finally:
        reset_user_context(user)
        reset_tenant_context(tenant)
    assert bound == ["ada"] and cursor.calls[0][1] == ("ada",)
