"""Hooks, redaction and policy resolution of the workflow node gate.

Split from ``test_node_gate`` (file-size cap): that module pins which nodes are
held and how a paused run resumes; this one pins what a pre-hook can do to the
call and how ``WORKFLOWS_AUTONOMY_LEVEL`` is read.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import httpx
import pytest

from baselith.core.config.workflows import WorkflowsConfig
from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.checkpoint import InMemoryCheckpointStore
from baselith.core.orchestration.contract import (
    AgentContract,
    Capabilities,
    ContractValidator,
)
from baselith.core.orchestration.hooks import (
    RedactArgs,
    ToolHookEvent,
    ToolHookRegistry,
)
from baselith.core.orchestration.limits import LoopBudget, LoopLimits
from baselith.core.workflows import nodes_http
from baselith.core.workflows.builder import NodeType, WorkflowNode
from baselith.core.workflows.catalog import WorkflowCatalog
from baselith.core.workflows.executor import ExecutionStatus, WorkflowExecutor
from baselith.core.workflows.node_gate import (
    http_category,
    node_category,
    tool_category,
)
from baselith.core.workflows.run_gate import autonomy_level, run_gate_kwargs
from baselith.core.workflows.runtime import WorkflowRuntime
from tests.unit.core.workflows.test_node_gate import (
    _chain,
    _code,
    _configure,
    _http,
    _World,
)

pytestmark = [pytest.mark.unit]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    monkeypatch.setattr(
        nodes_http,
        "resolve_pinned_target",
        lambda url, policy: (url, urlparse(url).hostname),
    )
    return _World()


class TestHooksAndRedaction:
    @staticmethod
    def _gate(registry: ToolHookRegistry) -> dict[str, Any]:
        return {
            "autonomy_policy": AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS),
            "tenant_id": None,
            "tool_hooks": registry,
        }

    async def test_a_pre_hook_that_refuses_stops_the_node(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, "fully_autonomous")
        registry = ToolHookRegistry()

        async def refuse(event: ToolHookEvent) -> None:
            raise RuntimeError("policy says no")

        registry.register("pre", "*", refuse)

        result = await world.executor().execute(
            _chain(_http("POST")), gate_context=self._gate(registry)
        )

        assert result.status is ExecutionStatus.FAILED
        assert world.requests == []

    async def test_a_requested_redaction_masks_what_is_sent(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, "fully_autonomous")
        registry = ToolHookRegistry()

        async def mask(event: ToolHookEvent) -> RedactArgs:
            return RedactArgs(("email",))

        registry.register("pre", "*", mask)
        node = _http("POST", json={"to": "jane@example.com"})

        result = await world.executor().execute(
            _chain(node), gate_context=self._gate(registry)
        )

        assert result.status is ExecutionStatus.COMPLETED
        assert b"jane@example.com" not in world.requests[0].content
        assert b"[EMAIL_REDACTED]" in world.requests[0].content

    async def test_a_requested_redaction_masks_what_the_snippet_receives(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, "fully_autonomous")
        registry = ToolHookRegistry()

        async def mask(event: ToolHookEvent) -> RedactArgs:
            return RedactArgs(("email",))

        registry.register("pre", "*", mask)
        node = _code(inputs={"who": "jane@example.com"})

        result = await world.executor().execute(
            _chain(node), gate_context=self._gate(registry)
        )

        assert result.status is ExecutionStatus.COMPLETED
        envs = world.runner.calls[0]["envs"]["WORKFLOW_INPUT"]
        assert "jane@example.com" not in envs and "EMAIL_REDACTED" in envs

    async def test_the_reviewer_sees_headers_by_name_never_the_operator_secret(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _configure(monkeypatch, "supervised")
        store = InMemoryCheckpointStore()
        executor = WorkflowExecutor(
            services={
                "http_credentials": {
                    "crm": {
                        "hosts": ["api.example.com"],
                        "headers": {"Authorization": "Bearer OPERATOR-SECRET"},
                    }
                },
                "http_client": httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda r: httpx.Response(200))
                ),
            }
        )
        catalog = WorkflowCatalog()
        catalog.register(
            _chain(
                _http(
                    "POST", headers={"X-Token": "client-token-123456"}, credential="crm"
                )
            )
        )
        runtime = WorkflowRuntime(
            catalog,
            config=config,
            executor_factory=lambda: executor,
            checkpoint_store=store,
        )

        paused = await runtime.run("w")

        preview = (await store.load(paused.run_id)).pending_approval["args_preview"]
        assert "OPERATOR-SECRET" not in preview
        assert '"sends_as":"crm"' in preview


class TestPolicyResolution:
    def test_empty_is_off(self) -> None:
        assert autonomy_level(WorkflowsConfig(WORKFLOWS_AUTONOMY_LEVEL="")) is None
        assert run_gate_kwargs(WorkflowsConfig(), _chain(), "r", None) == {}

    @pytest.mark.parametrize(
        ("raw", "level"),
        [
            ("supervised", AutonomyLevel.SUPERVISED),
            (" Semi_Autonomous ", AutonomyLevel.SEMI_AUTONOMOUS),
            ("FULLY_AUTONOMOUS", AutonomyLevel.FULLY_AUTONOMOUS),
        ],
    )
    def test_the_three_levels(self, raw: str, level: AutonomyLevel) -> None:
        assert autonomy_level(WorkflowsConfig(WORKFLOWS_AUTONOMY_LEVEL=raw)) is level

    def test_a_typo_is_supervised_never_off(self) -> None:
        config = WorkflowsConfig(WORKFLOWS_AUTONOMY_LEVEL="fully-autonomus")
        assert autonomy_level(config) is AutonomyLevel.SUPERVISED

    def test_the_gate_names_the_run_and_the_workflow(self) -> None:
        config = WorkflowsConfig(WORKFLOWS_AUTONOMY_LEVEL="supervised")
        gate = run_gate_kwargs(config, _chain(), "run-9", "ckpt")["gate_context"]

        assert gate["run_id"] == "run-9"
        assert gate["agent_id"] == "workflow:w"
        assert gate["checkpoint"] == "ckpt"
        assert gate["autonomy_policy"].level is AutonomyLevel.SUPERVISED
        assert "tenant_id" in gate

    def test_categories_follow_what_the_node_does_not_what_it_claims(self) -> None:
        assert http_category("get") == "read_only"
        assert http_category("HEAD") == "read_only"
        assert http_category("patch") == "external_side_effect"
        # A definition cannot declare its own HTTP write read-only.
        assert node_category(_http("POST", category="read_only")) == (
            "external_side_effect"
        )
        tool = WorkflowNode(
            id="t", type=NodeType.TOOL, label="t", config={"category": "bogus"}
        )
        assert tool_category(tool) == "destructive"
        assert (
            node_category(WorkflowNode(id="s", type=NodeType.START, label="s")) is None
        )


class TestWithoutAnAutonomyLevel:
    """With approval off, hooks still decide and nothing else is asked of a node."""

    async def test_a_hook_refuses_the_call(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, "")
        registry = ToolHookRegistry()

        async def refuse(event: ToolHookEvent) -> None:
            raise PermissionError("policy says no")

        registry.register("pre", "workflow_http", refuse)
        result = await world.executor().execute(
            _chain(_http("POST")), gate_context={"tool_hooks": registry}
        )
        assert result.status is ExecutionStatus.FAILED
        assert "policy says no" in (result.error or "")
        assert world.requests == []

    async def test_policy_contract_and_budget_stay_opt_in(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, "")
        contract = AgentContract(
            name="reader",
            version="1.0.0",
            identity="reads",
            capabilities=Capabilities(allowed_tools=["read"]),
        )
        gate = {
            "autonomy_policy": AutonomyPolicy(level=AutonomyLevel.SUPERVISED),
            "contract_validator": ContractValidator(contract),
            "loop_budget": LoopBudget(LoopLimits(max_tool_calls=0)),
        }
        result = await world.executor().execute(
            _chain(_http("POST")), gate_context=gate
        )
        assert result.status is ExecutionStatus.COMPLETED, result.error
        assert len(world.requests) == 1
