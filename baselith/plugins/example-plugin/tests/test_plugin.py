"""Tests for the example plugin.

Run with: ``python -m pytest --import-mode=importlib baselith/plugins/example-plugin/tests -q``
(``--import-mode=importlib`` because the plugin directory has a hyphen and an
``__init__.py``, which the default import mode cannot walk).

The plugin package is loaded through ``PluginLoader`` (the directory name
contains a hyphen, so it is not importable with a plain ``import`` statement).
``initialize`` is skipped at load time; it does no database work (the pool
opens lazily and the schema is created by ``init_schema`` at deploy time).
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from psycopg.types.json import Jsonb

from baselith.core.context import reset_tenant_context, set_tenant_context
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


async def test_example_plugin_initialization(monkeypatch: pytest.MonkeyPatch):
    plugin = await _load_plugin()
    persistence = __import__(
        f"{type(plugin).__module__.rsplit('.', 1)[0]}.persistence",
        fromlist=["init_pool", "ensure_schema", "close_pool"],
    )
    monkeypatch.setattr(persistence, "init_pool", AsyncMock())
    monkeypatch.setattr(persistence, "ensure_schema", AsyncMock())
    monkeypatch.setattr(persistence, "close_pool", AsyncMock())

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


async def test_plugin_registration(monkeypatch: pytest.MonkeyPatch):
    registry = PluginRegistry()
    loader = PluginLoader(PLUGINS_ROOT, registry)
    plugin = await loader.load_plugin(PLUGIN_DIR, initialize=False)
    assert plugin is not None

    # The registry refuses plugins that were not initialized first.
    persistence = __import__(
        f"{type(plugin).__module__.rsplit('.', 1)[0]}.persistence",
        fromlist=["init_pool", "ensure_schema"],
    )
    monkeypatch.setattr(persistence, "init_pool", AsyncMock())
    monkeypatch.setattr(persistence, "ensure_schema", AsyncMock())
    await plugin.initialize({})

    registry.register(plugin)

    assert "example-plugin" in registry
    assert registry.get("example-plugin") is plugin


async def test_initialize_does_no_database_work(monkeypatch: pytest.MonkeyPatch):
    """Serving-process init must not block boot on the database.

    Schema work is deploy-time (``init_schema`` / ``baselith plugin
    schema-init``); the pool opens lazily on first use. With PostgreSQL down,
    a schema step in ``initialize`` held boot for a full pool timeout.
    """
    plugin = await _load_plugin()
    persistence = __import__(
        f"{type(plugin).__module__.rsplit('.', 1)[0]}.persistence",
        fromlist=["init_pool", "ensure_schema"],
    )
    init_pool = AsyncMock()
    ensure_schema = AsyncMock()
    monkeypatch.setattr(persistence, "init_pool", init_pool)
    monkeypatch.setattr(persistence, "ensure_schema", ensure_schema)

    await plugin.initialize({})

    init_pool.assert_not_awaited()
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

    def cursor(self):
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
    monkeypatch.setattr(module, "get_connection", lambda: cursor)
    monkeypatch.setattr(
        module, "_storage_config", SimpleNamespace(postgres_enabled=True)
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
