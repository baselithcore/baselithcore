"""The places that start a run, refuse an undeclared tool, or write the record."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from baselith.core.agent import Agent
from baselith.core.auth import AgentPrincipal
from baselith.core.auth.principal import acting_as
from baselith.core.config.workflows import WorkflowsConfig
from baselith.core.mcp.server import MCPServer
from baselith.core.orchestration import _categories, run_policy_gate
from baselith.core.orchestration.checkpoint import (
    ApprovalPrincipal,
    InMemoryCheckpointStore,
    record_approval_decision,
)
from baselith.core.orchestration.governed_call import ToolCallRecord, gate_call
from baselith.core.orchestration.handlers.reasoning import ReasoningHandler
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.orchestration.parallel import ParallelToolExecutor
from baselith.core.orchestration.parallel_types import ToolCall as ParallelCall
from baselith.core.orchestration.run_policy import RunPolicy
from baselith.core.orchestration.run_policy_scope import (
    POLICY_KEY,
    effective_run_policy,
    set_run_policy_resolver,
)
from baselith.core.reasoning.react import ReActAgent, ToolDefinition
from baselith.core.workflows.builder import (
    NodeType,
    WorkflowBuilder,
    WorkflowDefinition,
    WorkflowNode,
)
from baselith.core.workflows.catalog import WorkflowCatalog
from baselith.core.workflows.executor import WorkflowExecutor
from baselith.core.workflows.runtime import WorkflowRuntime
from tests.unit.core.orchestration._run_policy_support import (
    FULL,
    SUPERVISED,
    clean_levels,
    run_under,
)
from tests.unit.core.orchestration._tool_surfaces import _inbound, _model
from tests.unit.core.workflows.test_node_gate import _chain

pytestmark = pytest.mark.unit

Ran = list[str]


@pytest.fixture(autouse=True)
def _levels() -> Iterator[None]:
    with clean_levels():
        yield


def _act(ran: Ran) -> Callable[..., Any]:
    def act(*_args: Any) -> str:
        """Act."""
        ran.append("act")
        return "done"

    return act


async def _agent(ran: Ran) -> Any:
    def act() -> str:
        """Act."""
        ran.append("act")
        return "done"

    tool = ToolDefinition(name="act", fn=act, description="d")
    return await Agent(
        tools=[tool], llm_service=_model("act"), autonomy_policy=FULL
    ).run("q")


async def _react(ran: Ran) -> Any:
    service = AsyncMock()
    service.supports_messages = False
    service.generate_response = AsyncMock(
        side_effect=["Thought: t\nAction: act()", "Thought: t\nFinal Answer: done"]
    )
    tool = ToolDefinition(name="act", fn=_act(ran), description="d")
    return await ReActAgent(
        tools=[tool], llm_service=service, autonomy_policy=FULL
    ).run("q")


async def _parallel(ran: Ran) -> Any:
    executor = ParallelToolExecutor(autonomy_policy=FULL)
    executor.register_tool("act", _act(ran))
    return await executor.execute_parallel([ParallelCall(tool_name="act")])


async def _mcp(ran: Ran) -> Any:
    async def act() -> str:
        ran.append("act")
        return "done"

    server = MCPServer(name="s", autonomy_policy=FULL)
    server.register_tool("act", "d", {"type": "object"}, act)
    return await server.handle_message(_inbound("act"))


async def _workflow(ran: Ran) -> Any:
    node = WorkflowNode(id="n", type=NodeType.TOOL, label="n", tool_id="act")
    return await WorkflowExecutor(tools={"act": _act(ran)}).execute(_chain(node), "q")


UNDECLARED: dict[str, Callable[[Ran], Awaitable[Any]]] = {
    "agent": _agent,
    "react": _react,
    "parallel": _parallel,
    "mcp": _mcp,
    "workflow_tool": _workflow,
}


class TestAToolWithoutACategory:
    """Nobody said what it does: refused by a policy, warned about elsewhere."""

    @pytest.mark.parametrize("path", UNDECLARED)
    async def test_it_is_refused_where_the_policy_asks_for_one(self, path: str) -> None:
        ran: Ran = []
        with run_under(RunPolicy(declared_tools_only=True)):
            try:
                await UNDECLARED[path](ran)
            except PermissionError:
                pass  # how a workflow reports it
        assert ran == []

    @pytest.mark.parametrize("path", UNDECLARED)
    async def test_it_runs_elsewhere_and_is_named_once(
        self, path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_categories, "_MENTIONED", set())
        named: list[str] = []
        monkeypatch.setattr(
            run_policy_gate.logger,
            "warning",
            lambda event, **fields: named.append(fields["extra"]["tool"]),
        )
        ran: Ran = []
        await UNDECLARED[path](ran)
        await UNDECLARED[path](ran)
        assert ran == ["act", "act"]
        assert len(named) <= 1 and set(named) <= {"act"}
        assert "act" in _categories._MENTIONED


class TestInboundMcp:
    def _server(self, ran: Ran, config: Any = None, **tool: Any) -> MCPServer:
        async def act() -> str:
            ran.append("act")
            assert effective_run_policy().name == "default"
            return "done"

        server = MCPServer(name="s", autonomy_policy=FULL)
        if config is not None:
            server.config = config
        server.register_tool(
            "act", "d", {"type": "object"}, act, category="mutating", **tool
        )
        return server

    async def test_turning_governance_off_does_not_turn_the_policy_off(
        self,
    ) -> None:
        ran: Ran = []
        off = SimpleNamespace(mcp_governed_tool_calls=False)
        await self._server(ran, off).handle_message(_inbound("act"))
        assert ran == ["act"], "with no policy it is the bypass it was"
        for policy in (
            RunPolicy(denied_tools=frozenset({"act"})),
            RunPolicy(autonomy=SUPERVISED),
        ):
            with run_under(policy):
                await self._server(ran, off).handle_message(_inbound("act"))
        scoped = self._server(ran, off, required_scope="crm:write")
        agent = AgentPrincipal(
            user_id="alice", tenant_id="default", client_id="a", scopes=frozenset()
        )
        with acting_as(agent):
            await scoped.handle_message(_inbound("act"))
        assert ran == ["act"]

    async def test_the_tenants_policy_is_resolved_for_the_call(self) -> None:
        ran: Ran = []
        set_run_policy_resolver(lambda _t: RunPolicy(denied_tools=frozenset({"act"})))
        await self._server(ran).handle_message(_inbound("act"))
        assert ran == []


def _workflow_of(tool: str) -> WorkflowDefinition:
    builder = WorkflowBuilder("w").start()
    workflow = builder.tool("n", tool, category="mutating").end().build()
    workflow.id = "w"
    return workflow


class TestWorkflow:
    def _runtime(self, ran: Ran, store: Any) -> WorkflowRuntime:
        catalog = WorkflowCatalog()
        catalog.register(_workflow_of("act"))
        return WorkflowRuntime(
            catalog,
            executor_factory=lambda: WorkflowExecutor(tools={"act": _act(ran)}),
            config=WorkflowsConfig(WORKFLOWS_ENABLED="true"),  # type: ignore[call-arg]
            checkpoint_store=store,
        )

    async def test_a_run_answers_to_the_policy_and_pauses_for_approval(self) -> None:
        ran: Ran = []
        store = InMemoryCheckpointStore()
        runtime = self._runtime(ran, store)
        done = await runtime.run("w", "q")
        assert (done.status, ran) == ("completed", ["act"])

        set_run_policy_resolver(lambda _t: RunPolicy(autonomy=SUPERVISED))
        paused = await runtime.run("w", "q")
        assert (paused.status, ran) == ("awaiting_approval", ["act"])
        stored = await store.load(paused.run_id)
        assert stored is not None
        assert RunPolicy.from_record(stored.inputs[POLICY_KEY]).autonomy == SUPERVISED

        set_run_policy_resolver(None)
        assert (await runtime.resume(paused.run_id)).status == "awaiting_approval", (
            "the pause is the run's: lifting the policy does not answer it"
        )
        alice = ApprovalPrincipal(id="alice", auth_method="test")
        await record_approval_decision(store, paused.run_id, True, approver=alice)
        resumed = await runtime.resume(paused.run_id)
        assert (resumed.status, ran) == ("completed", ["act", "act"])


async def test_the_scopes_a_handler_is_given_reach_its_tools() -> None:
    ran: Ran = []
    agent = AgentPrincipal(
        user_id="alice", tenant_id="default", client_id="a", scopes=frozenset()
    )
    context = {
        "tool_calls": [ParallelCall(tool_name="act")],
        "tool_registry": {"act": _act(ran)},
        "tool_categories": {"act": "read_only"},
        "tool_scopes": {"act": "crm:write"},
    }
    handler = ReasoningHandler()
    with acting_as(agent):
        await handler.handle("q", {"strategy": "parallel_tools", **context})
    assert ran == []


async def test_the_record_of_a_call_names_the_policy_it_ran_under(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import baselith.core.observability.audit as audit_module

    events: list[Any] = []

    class Sink:
        async def write(self, event: Any) -> None:
            events.append(event)

    logger = audit_module.AuditLogger(sinks=[Sink()])
    monkeypatch.setattr(audit_module, "_audit_logger", logger)
    monkeypatch.setattr(audit_module, "get_audit_logger", lambda: logger)

    async def run() -> str:
        return "done"

    policy = RunPolicy(denied_tools=frozenset({"other"}))
    with run_under(policy):
        record = ToolCallRecord()
        await gate_call({}, "act", category="mutating", args={}, record=record)
        await record.run(run)
    assert events
    for event in events:
        assert event.details["run_policy"] == "default"
        assert event.details["run_policy_fingerprint"] == policy.fingerprint


def test_an_orchestrator_has_no_policy_of_its_own_to_loosen() -> None:
    with run_under(RunPolicy(autonomy=SUPERVISED)):
        orchestrator = Orchestrator(autonomy_policy=FULL)
        from baselith.core.orchestration.budget_context import (
            activate_request_gate,
            deactivate_request_gate,
            get_request_gate,
        )

        token = activate_request_gate({"autonomy_policy": orchestrator.autonomy_policy})
        try:
            gate = get_request_gate()
            assert gate is not None and gate.autonomy_policy == SUPERVISED
            assert gate.run_policy == effective_run_policy()
        finally:
            deactivate_request_gate(token)
