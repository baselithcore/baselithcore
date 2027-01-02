"""The scopes a delegation was granted limit the tools it can run.

A tool may name the scope it needs. An agent acting for someone else on a token
without that scope gets the call refused, on every surface that runs the tool; a
person acting for themselves has roles, not scopes, and is not asked.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from baselith.core.agent import Agent
from baselith.core.agent.as_tool import agent_tool
from baselith.core.auth import AgentPrincipal
from baselith.core.auth.principal import acting_as
from baselith.core.connectors import ConnectorCapability, ConnectorSpec
from baselith.core.connectors.tools import connector_tool_definitions
from baselith.core.connectors.types import ActionResult, ActionSpec
from baselith.core.mcp.server import MCPServer
from baselith.core.orchestration.autonomy import AutonomyPolicy
from baselith.core.orchestration.parallel import ParallelToolExecutor
from baselith.core.orchestration.parallel_types import ToolCall as ParallelCall
from baselith.core.orchestration.run_policy_gate import (
    DelegatedScopeError,
    hold_to_policy,
)
from baselith.core.reasoning.react import ReActAgent, ToolDefinition
from baselith.core.workflows.builder import NodeType, WorkflowNode
from baselith.core.workflows.executor import WorkflowExecutor
from tests.unit.core.orchestration._run_policy_support import FULL, clean_levels
from tests.unit.core.orchestration._tool_surfaces import _inbound, _model
from tests.unit.core.workflows.test_node_gate import _chain

pytestmark = pytest.mark.unit

Ran = list[str]
SCOPE = "crm:write"


def _delegation(*scopes: str) -> AgentPrincipal:
    return AgentPrincipal(
        user_id="alice",
        tenant_id="default",
        client_id="agent-7",
        scopes=frozenset(scopes),
    )


def _tool(ran: Ran) -> ToolDefinition:
    def act() -> str:
        """Act."""
        ran.append("act")
        return "done"

    return ToolDefinition(
        name="act",
        fn=act,
        description="d",
        category="read_only",
        required_scope=SCOPE,
    )


async def _agent(ran: Ran) -> Any:
    return await Agent(tools=[_tool(ran)], llm_service=_model("act")).run("q")


async def _nested_agent(ran: Ran) -> Any:
    """An agent offered as the tool of another one."""
    inner = Agent(tools=[_tool(ran)], llm_service=_model("act"))
    return await Agent(
        tools=[agent_tool(inner, name="inner", description="d", category="read_only")],
        llm_service=_model("inner", {"task": "q"}),
    ).run("q")


async def _react(ran: Ran) -> Any:
    service = AsyncMock()
    service.supports_messages = False
    service.generate_response = AsyncMock(
        side_effect=["Thought: t\nAction: act()", "Thought: t\nFinal Answer: done"]
    )
    return await ReActAgent(tools=[_tool(ran)], llm_service=service).run("q")


async def _parallel(ran: Ran) -> Any:
    executor = ParallelToolExecutor()
    executor.register_tool(
        "act", _tool(ran).fn, category="read_only", required_scope=SCOPE
    )
    return await executor.execute_parallel([ParallelCall(tool_name="act")])


async def _connector(ran: Ran) -> Any:
    class Crm:
        spec = ConnectorSpec(
            name="crm",
            display_name="CRM",
            capabilities=frozenset({ConnectorCapability.ACTION}),
            actions=(
                ActionSpec(
                    name="act",
                    description="d",
                    category="read_only",
                    required_scope=SCOPE,
                ),
            ),
        )

        async def invoke(self, _action: str, _params: Any) -> ActionResult:
            ran.append("act")
            return ActionResult(ok=True)

    (tool,) = connector_tool_definitions(Crm())  # type: ignore[arg-type]
    return await Agent(tools=[tool], llm_service=_model("crm.act")).run("q")


async def _mcp(ran: Ran) -> Any:
    async def act() -> str:
        ran.append("act")
        return "done"

    server = MCPServer(name="s", autonomy_policy=AutonomyPolicy())
    server.register_tool(
        "act",
        "d",
        {"type": "object"},
        act,
        category="read_only",
        required_scope=SCOPE,
    )
    return await server.handle_message(_inbound("act"))


async def _workflow(ran: Ran) -> Any:
    async def act(_last: Any) -> str:
        ran.append("act")
        return "done"

    act.required_scope = SCOPE  # type: ignore[attr-defined]
    node = WorkflowNode(
        id="n",
        type=NodeType.TOOL,
        label="n",
        tool_id="act",
        config={"category": "read_only"},
    )
    return await WorkflowExecutor(tools={"act": act}).execute(_chain(node), "q")


PATHS: dict[str, Callable[[Ran], Awaitable[Any]]] = {
    "agent": _agent,
    "nested_agent": _nested_agent,
    "react": _react,
    "parallel": _parallel,
    "connector": _connector,
    "mcp": _mcp,
    "workflow_tool": _workflow,
}
every_path = pytest.mark.parametrize("path", PATHS)


@pytest.fixture(autouse=True)
def _levels() -> Iterator[None]:
    with clean_levels():
        yield


async def _ran(path: str, principal: AgentPrincipal | None) -> bool:
    ran: Ran = []
    with acting_as(principal):
        try:
            await PATHS[path](ran)
        except PermissionError:
            pass  # how some surfaces report a refusal
    return ran == ["act"]


@every_path
@pytest.mark.parametrize("granted", [(), ("crm:read",), ("mail:*",)])
async def test_a_delegation_without_the_scope_is_refused(
    path: str, granted: tuple[str, ...]
) -> None:
    assert not await _ran(path, _delegation(*granted))


@every_path
@pytest.mark.parametrize("granted", [(SCOPE,), ("crm:*",)])
async def test_one_that_holds_it_runs_the_tool(
    path: str, granted: tuple[str, ...]
) -> None:
    assert await _ran(path, _delegation(*granted))


@every_path
async def test_who_acts_for_themselves_is_not_asked(path: str) -> None:
    assert await _ran(path, None)
    assert await _ran(path, AgentPrincipal(user_id="alice", tenant_id="default"))


def test_the_refusal_names_the_scope() -> None:
    with acting_as(_delegation()), pytest.raises(DelegatedScopeError, match=SCOPE):
        hold_to_policy({}, "act", "read_only", SCOPE)


def test_a_policy_that_allows_the_tool_does_not_grant_the_scope() -> None:
    with acting_as(_delegation()), pytest.raises(DelegatedScopeError):
        hold_to_policy({"autonomy_policy": FULL}, "act", "destructive", SCOPE)
