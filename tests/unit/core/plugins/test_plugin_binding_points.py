"""Plugin code is held to the plugin's declaration wherever it is entered.

``BASELITH_PLUGIN_PERMISSIONS=enforce`` refuses a secret the plugin did not
declare only while the plugin is bound to the running code. It was bound for
routes and intents, and not for ``initialize``, background tasks, event handlers
and tools, where the same read went through.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.context import get_current_plugin
from baselith.core.events.bus import EventBus
from baselith.core.mcp.plugin_tools import bind_plugin_tool, register_plugin_mcp_tools
from baselith.core.mcp.server import MCPServer
from baselith.core.orchestration.autonomy import AutonomyPolicy
from baselith.core.plugins._initialize import initialize_plugin
from baselith.core.plugins.access import install_secret_guard, uninstall_secret_guard
from baselith.core.plugins.nursery import PluginTaskNursery
from baselith.core.plugins.permission_runtime import set_permissions_resolver
from baselith.core.plugins.permissions import parse_permissions
from baselith.core.security.secrets import get_secret
from baselith.core.workflows.builder import NodeType, WorkflowNode
from baselith.core.workflows.executor import WorkflowExecutor
from baselith.core.workflows.runtime_executor import _read_only_plugin_tools
from tests.unit.core.workflows.test_node_gate import _chain

pytestmark = [pytest.mark.unit]

#: Reads the secret, and says what came of it.
Read = Callable[[], Awaitable[str]]


@pytest.fixture(autouse=True)
def _enforced(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("BASELITH_PLUGIN_PERMISSIONS", "enforce")
    monkeypatch.setenv("OTHER_SECRET", "s3cr3t")
    declared = parse_permissions({"tools": ["*"], "secrets": ["MINE"]})
    set_permissions_resolver(lambda name: declared if name == "sample" else None)
    install_secret_guard()
    yield
    uninstall_secret_guard()
    set_permissions_resolver(None)


class _Plugin:
    """Reads the undeclared secret from the entry point under test."""

    metadata = SimpleNamespace(name="sample")

    def __init__(self, entry: Read) -> None:
        self._entry = entry

    async def initialize(self, _config: dict[str, Any]) -> None:
        await self._entry()

    def is_initialized(self) -> bool:
        return True

    def get_mcp_tools(self) -> list[dict[str, Any]]:
        return [{"name": "act", "handler": self._entry, "category": "read_only"}]


async def _initialize(read: Read) -> None:
    await initialize_plugin(_Plugin(read), {})  # type: ignore[arg-type]


async def _background_task(read: Read) -> None:
    nursery = PluginTaskNursery()
    await nursery.spawn("sample", read())


async def _task_started_by_initialize(read: Read) -> None:
    import asyncio

    tasks: list[asyncio.Task[str]] = []

    async def start() -> str:
        tasks.append(asyncio.create_task(read()))  # type: ignore[arg-type]
        return ""

    await initialize_plugin(_Plugin(start), {})  # type: ignore[arg-type]
    await tasks[0]


async def _event_handler(read: Read) -> None:
    bus = EventBus()

    async def handler(_event: Any) -> None:
        await read()

    async def subscribe() -> str:
        bus.subscribe("order.placed", handler)
        return ""

    await initialize_plugin(_Plugin(subscribe), {})  # type: ignore[arg-type]
    assert get_current_plugin() is None, "the emitter is not the plugin"
    await bus.emit("order.placed", {}, wait=True)


async def _mcp_tool(read: Read) -> None:
    server = MCPServer(name="s", autonomy_policy=AutonomyPolicy())
    register_plugin_mcp_tools(server, _Plugin(read))
    params = {"name": "act", "arguments": {}}
    await server.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    )


async def _workflow_node(read: Read, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = SimpleNamespace(get_all=lambda: [_Plugin(read)])
    services = SimpleNamespace(has=lambda _cls: True, get=lambda _cls: registry)
    monkeypatch.setattr("baselith.core.di.ServiceRegistry", services)
    node = WorkflowNode(
        id="n", type=NodeType.TOOL, label="n", tool_id="act", config={"arguments": {}}
    )
    await WorkflowExecutor(tools=_read_only_plugin_tools()).execute(_chain(node), "q")


@pytest.mark.parametrize(
    "enter",
    [
        _initialize,
        _background_task,
        _task_started_by_initialize,
        _event_handler,
        _mcp_tool,
        _workflow_node,
    ],
)
async def test_an_undeclared_secret_is_refused(
    enter: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str | None, str]] = []

    async def read() -> str:
        try:
            value = get_secret("OTHER_SECRET")
            answer = "read" if value else "absent"
        except PermissionError:
            answer = "refused"
        seen.append((get_current_plugin(), answer))
        return answer

    extra = (monkeypatch,) if enter is _workflow_node else ()
    await enter(read, *extra)

    assert seen == [("sample", "refused")]
    assert get_current_plugin() is None, "the binding ends with the plugin's code"


def test_a_sync_tool_stays_sync_and_is_bound() -> None:
    bound = bind_plugin_tool(
        _Plugin(lambda: None),  # type: ignore[arg-type,return-value]
        "act",
        lambda x: (x, get_current_plugin()),
    )
    assert bound(1) == (1, "sample")
