"""Every way the framework runs a tool, as one callable each.

Shared by ``test_tool_execution_paths.py``: each surface performs ``effect`` once,
through the executor that serves it in production, and hides how that executor
reports what happened. A new executor of tools gets an entry here.
"""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx

from baselith.core.agent import Agent
from baselith.core.connectors import ConnectorCapability, ConnectorSpec
from baselith.core.connectors.tools import connector_tool_definitions
from baselith.core.connectors.types import ActionResult, ActionSpec
from baselith.core.mcp.client_types import MCPToolInfo
from baselith.core.mcp.declarative import make_mcp_tool_fns
from baselith.core.mcp.modern import MODERN_PROTOCOL_VERSION, PROTOCOL_VERSION_KEY
from baselith.core.mcp.plugin_tools import register_plugin_mcp_tools
from baselith.core.mcp.server import MCPServer
from baselith.core.mcp.tasks import EXTENSION_ID
from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.handlers.swarm_handler import SwarmHandler
from baselith.core.orchestration.parallel import ParallelToolExecutor
from baselith.core.orchestration.parallel_types import ToolCall as ParallelCall
from baselith.core.reasoning.react import ReActAgent, ToolDefinition
from baselith.core.reasoning.tot.execution import ENFORCEMENT_CONTEXT, run_thought_code
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall
from baselith.core.workflows.builder import NodeType, WorkflowNode
from baselith.core.workflows.executor import WorkflowExecutor
from baselith.plugins.browser_agent.agent import BrowserAgent
from baselith.plugins.browser_agent.types import (
    BrowserAction,
    BrowserActionType,
    PageState,
)
from baselith.plugins.coding_agent import CodingAgent
from baselith.plugins.coding_agent.runner.durable import durable_tests
from tests.unit.core.workflows.test_node_gate import _chain
from tests.unit.plugins_tests.coding_agent_fakes import (
    ADD_TESTS,
    GOOD_ADD,
    LocalSandbox,
)

#: What the surface's tool does: returns a value, or raises.
Effect = Callable[[], Awaitable[Any]]

FULL = AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)


@dataclass(frozen=True)
class Surface:
    """One execution path: the name its tool is known by, and how to run it."""

    name: str
    tool: str
    run: Callable[[Effect], Awaitable[Any]]
    #: The shape in which this surface's tool *returns* a failure, if it can.
    refusal: Any = None


def _model(tool: str, arguments: dict[str, Any] | None = None) -> Any:
    """A model that calls ``tool`` once, then answers."""
    service = AsyncMock()
    service.supports_messages = True
    turns = [
        LLMResult(
            tool_calls=[ToolCall(id="t1", name=tool, arguments=arguments or {})],
            stop_reason="tool_use",
        ),
        LLMResult(text="done", stop_reason="end_turn"),
    ]
    service.generate_messages = AsyncMock(
        side_effect=lambda *_a, **_k: turns.pop(0) if len(turns) > 1 else turns[0]
    )
    return service


def _definition(effect: Effect) -> ToolDefinition:
    async def act() -> Any:
        return await effect()

    return ToolDefinition(
        name="act", fn=act, description="d", category="external_side_effect"
    )


async def _agent(effect: Effect) -> Any:
    return await Agent(tools=[_definition(effect)], llm_service=_model("act")).run("q")


async def _react(effect: Effect) -> Any:
    service = AsyncMock()
    service.supports_messages = False
    service.generate_response = AsyncMock(
        side_effect=["Thought: t\nAction: act()", "Thought: t\nFinal Answer: done"]
    )
    agent = ReActAgent(
        tools=[_definition(effect)], llm_service=service, autonomy_policy=FULL
    )
    return await agent.run("q")


async def _mounted(effect: Effect) -> Any:
    async def call_tool(_server: str, _tool: str, _arguments: Any) -> Any:
        return await effect()

    (tool,) = make_mcp_tool_fns(
        SimpleNamespace(call_tool=call_tool),  # type: ignore[arg-type]
        "remote",
        [MCPToolInfo(name="act", description="", input_schema={"type": "object"})],
        autonomy_category="external_side_effect",
        wire_names=True,
    )
    return await Agent(tools=[tool], llm_service=_model("remote__act")).run("q")


async def _parallel(effect: Effect) -> Any:
    executor = ParallelToolExecutor(autonomy_policy=FULL)
    executor.register_tool("act", effect, category="external_side_effect")
    return await executor.execute_parallel([ParallelCall(tool_name="act")])


async def _thought(effect: Effect) -> Any:
    token = ENFORCEMENT_CONTEXT.set({"autonomy_policy": FULL})
    sandbox = SimpleNamespace(execute_code_async=lambda _code: effect())
    try:
        return await run_thought_code(sandbox, "print(1)")
    finally:
        ENFORCEMENT_CONTEXT.reset(token)


async def _swarm(effect: Effect) -> Any:
    handler = SwarmHandler(llm_service=AsyncMock())
    handler._auction = lambda *_a, **_k: effect()  # type: ignore[method-assign,assignment]
    with contextlib.suppress(Exception):
        return await handler._execute_single(
            {"description": "d", "capability": "act"}, "q", None
        )


def _inbound(tool: str, *, as_task: bool = False) -> dict[str, Any]:
    params: dict[str, Any] = {"name": tool, "arguments": {}}
    if as_task:
        params["_meta"] = {
            PROTOCOL_VERSION_KEY: MODERN_PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientCapabilities": {
                "extensions": {EXTENSION_ID: {}}
            },
        }
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}


async def _mcp(effect: Effect) -> Any:
    server = MCPServer(name="s", autonomy_policy=FULL)
    server.register_tool(
        "act", "d", {"type": "object"}, effect, category="external_side_effect"
    )
    return await server.handle_message(_inbound("act"))


async def _mcp_task(effect: Effect) -> Any:
    server = MCPServer(name="s", autonomy_policy=FULL)
    server.register_tool(
        "act",
        "d",
        {"type": "object"},
        effect,
        category="external_side_effect",
        long_running=True,
    )
    answer = await server.handle_message(_inbound("act", as_task=True))
    for task in list(server._tasks_store._tasks.values()):
        if task._task is not None:
            await task._task
    return answer


def sample_plugin(effect: Effect, name: str = "sample") -> Any:
    """A plugin offering ``effect`` as its one read-only tool ``act``."""
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        is_initialized=lambda: True,
        get_mcp_tools=lambda: [
            {"name": "act", "handler": effect, "category": "read_only"}
        ],
    )


async def _mcp_plugin(effect: Effect) -> Any:
    server = MCPServer(name="s", autonomy_policy=AutonomyPolicy())
    register_plugin_mcp_tools(server, sample_plugin(effect))
    return await server.handle_message(_inbound("act"))


def _node(kind: NodeType, **config: Any) -> WorkflowNode:
    return WorkflowNode(
        id="n", type=kind, label="n", config=config, tool_id=config.pop("tool_id", None)
    )


async def _workflow(node: WorkflowNode, **executor: Any) -> Any:
    return await WorkflowExecutor(**executor).execute(_chain(node), "q")


async def _tool_node(effect: Effect) -> Any:
    async def act(_last: Any) -> Any:
        return await effect()

    return await _workflow(
        _node(NodeType.TOOL, tool_id="act", category="mutating"), tools={"act": act}
    )


async def _http_node(effect: Effect) -> Any:
    async def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=await effect())

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        return await _workflow(
            _node(NodeType.HTTP, url="https://api.example.com/x", method="POST"),
            services={"http_client": client},
        )


async def _code_node(effect: Effect) -> Any:
    async def runner(_code: str, **_options: Any) -> Any:
        return await effect()

    return await _workflow(
        _node(NodeType.CODE, code="print(1)"), services={"code_runner": runner}
    )


async def _agent_node(effect: Effect) -> Any:
    agent = Agent(tools=[_definition(effect)], llm_service=_model("act"))
    node = WorkflowNode(id="n", type=NodeType.AGENT, label="n", agent_id="a")
    return await _workflow(node, agents={"a": agent})


async def _connector(effect: Effect) -> Any:
    class Crm:
        spec = ConnectorSpec(
            name="crm",
            display_name="CRM",
            capabilities=frozenset({ConnectorCapability.ACTION}),
            actions=(
                ActionSpec(
                    name="act", description="d", category="external_side_effect"
                ),
            ),
        )

        async def invoke(self, _action: str, _params: Any) -> ActionResult:
            return await effect()

    (tool,) = connector_tool_definitions(Crm())  # type: ignore[arg-type]
    return await Agent(tools=[tool], llm_service=_model("crm.act")).run("q")


async def _browser(effect: Effect) -> Any:
    actions = [
        BrowserAction(BrowserActionType.CLICK, selector="#go"),
        BrowserAction(BrowserActionType.DONE),
    ]
    agent = BrowserAgent(max_steps=3, vision_service=AsyncMock())
    agent._page = SimpleNamespace(
        url="https://example.com", click=lambda *_a, **_k: effect()
    )
    agent.get_page_state = AsyncMock(  # type: ignore[method-assign]
        return_value=PageState("https://example.com", "t", "Zm9v", 1, 1)
    )
    agent.decide_next_action = AsyncMock(side_effect=actions)  # type: ignore[method-assign]
    return await agent.execute_task("q")


async def _coding(effect: Effect) -> Any:
    async def execute(script: str, **options: Any) -> Any:
        result = await effect()
        if result.exit_code:
            return result
        # The script's own report is what says the tests ran.
        return await LocalSandbox().execute_code_async(script, **options)

    agent = CodingAgent()
    agent._sandbox = SimpleNamespace(execute_code_async=execute)
    return await durable_tests(None, GOOD_ADD, ADD_TESTS, agent._run_tests)


def _exit(code: int) -> Any:
    return SimpleNamespace(exit_code=code, stdout="1", stderr="bad", execution_time=0.1)


SURFACES: tuple[Surface, ...] = (
    Surface("agent", "act", _agent, {"status": "error"}),
    Surface("react", "act", _react, {"success": False}),
    Surface("mounted_mcp_server", "remote__act", _mounted),
    Surface("parallel", "act", _parallel, {"ok": False}),
    Surface("tree_of_thoughts", "execute_code", _thought, _exit(1)),
    Surface("swarm", "swarm_subtask:act", _swarm, {"success": False}),
    Surface("mcp", "act", _mcp, {"error": "no"}),
    Surface("mcp_task", "act", _mcp_task, {"error": "no"}),
    Surface("mcp_plugin_tool", "act", _mcp_plugin, {"error": "no"}),
    Surface("workflow_tool", "act", _tool_node, {"status": "failed"}),
    Surface("workflow_http", "workflow_http", _http_node),
    Surface("workflow_code", "workflow_code", _code_node, _exit(1)),
    Surface("workflow_agent", "act", _agent_node, {"error": "no"}),
    Surface("connector", "crm.act", _connector, ActionResult(ok=False, error="no")),
    Surface("browser", "browser_click", _browser),
    Surface("coding_agent", "execute_code", _coding, _exit(1)),
)

#: What each surface's tool returns when it works.
ANSWERS: dict[str, Any] = {
    "tree_of_thoughts": _exit(0),
    "workflow_code": _exit(0),
    "coding_agent": _exit(0),
    "connector": ActionResult(ok=True),
}

__all__ = ["ANSWERS", "FULL", "SURFACES", "Effect", "Surface", "sample_plugin"]
