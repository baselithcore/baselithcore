"""HTTP and CODE workflow nodes are held to the run's autonomy policy, opt-in.

A catalog run handed the executor no gate context, and the HTTP and CODE nodes
never called the chokepoint even when one was handed: a workflow could POST to a
remote system or run a snippet under no policy, however the deployment had set
the autonomy level for the same actions asked through a tool. With
``WORKFLOWS_AUTONOMY_LEVEL`` set, a catalog run carries a policy at that level
with its durable checkpoint as the approval channel, and an HTTP write or a CODE
node asks for approval; GET and every workflow of a deployment that never set
the variable behave exactly as before.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest

from baselith.core.config.workflows import WorkflowsConfig
from baselith.core.orchestration.autonomy import AutonomyPolicy
from baselith.core.orchestration.checkpoint import (
    ApprovalPrincipal,
    InMemoryCheckpointStore,
    record_approval_decision,
)
from baselith.core.workflows import nodes_http
from baselith.core.workflows.builder import (
    NodeType,
    WorkflowBuilder,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
)
from baselith.core.workflows.catalog import WorkflowCatalog
from baselith.core.workflows.executor import ExecutionStatus, WorkflowExecutor
from baselith.core.workflows.node_gate import (
    node_category,
)
from baselith.core.workflows.runtime import (
    AWAITING_APPROVAL,
    COMPLETED,
    FAILED,
    WorkflowRuntime,
)

pytestmark = [pytest.mark.unit]

URL = "https://api.example.com/payments"


def _chain(*nodes: WorkflowNode, wf_id: str = "w") -> WorkflowDefinition:
    wf = WorkflowDefinition(id=wf_id, name=wf_id)
    previous = WorkflowNode(id="start", type=NodeType.START, label="s")
    wf.add_node(previous)
    for node in (*nodes, WorkflowNode(id="end", type=NodeType.END, label="e")):
        wf.add_node(node)
        wf.add_edge(
            WorkflowEdge(
                id=f"{previous.id}>{node.id}", source_id=previous.id, target_id=node.id
            )
        )
        previous = node
    return wf


def _http(method: str = "POST", **config: Any) -> WorkflowNode:
    config = {"url": URL, "method": method, "json": {"amount": 5}, **config}
    return WorkflowNode(id="h", type=NodeType.HTTP, label="h", config=config)


def _code(**config: Any) -> WorkflowNode:
    config = {"code": "print(1)", **config}
    return WorkflowNode(id="c", type=NodeType.CODE, label="c", config=config)


class _Runner:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, code: str, *, envs: dict[str, str], timeout: Any) -> Any:
        self.calls.append({"code": code, "envs": envs})
        return SimpleNamespace(stdout='{"ok": 1}', stderr="", exit_code=0)


class _World:
    """The outside world a workflow can reach: HTTP requests and the sandbox."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.runner = _Runner()

    def executor(self) -> WorkflowExecutor:
        def respond(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(200, json={"done": True})

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        return WorkflowExecutor(
            services={"http_client": client, "code_runner": self.runner},
            tools={"act": lambda value=None: "acted"},
        )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    monkeypatch.setattr(
        nodes_http,
        "resolve_pinned_target",
        lambda url, policy: (url, urlparse(url).hostname),
    )
    return _World()


def _configure(monkeypatch: pytest.MonkeyPatch, level: str = "") -> WorkflowsConfig:
    config = WorkflowsConfig(
        WORKFLOWS_ENABLED="true",
        WORKFLOWS_CODE_ENABLED="true",
        WORKFLOWS_AUTONOMY_LEVEL=level,
    )
    monkeypatch.setattr(
        "baselith.core.config.workflows.get_workflows_config", lambda: config
    )
    return config


def _runtime(
    wf: WorkflowDefinition,
    world: _World,
    config: WorkflowsConfig,
    store: InMemoryCheckpointStore | None,
) -> WorkflowRuntime:
    catalog = WorkflowCatalog()
    catalog.register(wf)
    executor = world.executor()
    return WorkflowRuntime(
        catalog,
        config=config,
        executor_factory=lambda: executor,
        checkpoint_store=store,
    )


async def _approve(store: InMemoryCheckpointStore, run_id: str, approved: bool) -> None:
    assert await record_approval_decision(
        store,
        run_id,
        approved,
        approver=ApprovalPrincipal(id="alice", auth_method="test"),
    )


class TestUnsetKeepsEveryWorkflowAsItWas:
    async def test_the_runtime_passes_no_gate_context(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _configure(monkeypatch, "")
        seen: dict[str, Any] = {}

        class Executor:
            async def execute(self, workflow: Any, input_data: Any, **kwargs: Any):
                seen.update(kwargs)
                from baselith.core.workflows.executor import WorkflowResult

                return WorkflowResult(
                    workflow_id=workflow.id, status=ExecutionStatus.COMPLETED
                )

        catalog = WorkflowCatalog()
        catalog.register(_chain(_http()))
        runtime = WorkflowRuntime(
            catalog, config=config, executor_factory=lambda: Executor()
        )

        record = await runtime.run("w")

        assert record.status == COMPLETED
        assert seen == {"checkpoint": None}

    async def test_a_post_runs_without_asking_and_no_checkpoint_is_opened(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _configure(monkeypatch, "")
        store = InMemoryCheckpointStore()
        runtime = _runtime(_chain(_http("POST")), world, config, store)

        record = await runtime.run("w")

        assert record.status == COMPLETED
        assert len(world.requests) == 1
        assert await store.list_resumable() == []

    async def test_a_run_with_a_gate_context_still_ignores_http_and_code(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The orchestrator's flow handler passes the request's context."""
        _configure(monkeypatch, "")
        gate = {"autonomy_policy": AutonomyPolicy(), "tenant_id": None}

        result = await world.executor().execute(
            _chain(_http("POST"), _code(), wf_id="x"), gate_context=gate
        )

        assert result.status is ExecutionStatus.COMPLETED
        assert len(world.requests) == 1 and len(world.runner.calls) == 1

    async def test_tool_nodes_keep_their_gate(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The existing TOOL gate is untouched by the setting."""
        _configure(monkeypatch, "")
        tool = WorkflowNode(id="t", type=NodeType.TOOL, label="t", tool_id="act")
        gate = {"autonomy_policy": AutonomyPolicy(), "tenant_id": None}

        result = await world.executor().execute(_chain(tool), gate_context=gate)

        assert result.status is ExecutionStatus.FAILED  # undeclared = destructive


class TestHttpUnderASupervisedRun:
    async def test_a_post_pauses_for_approval_and_sends_nothing(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _configure(monkeypatch, "supervised")
        store = InMemoryCheckpointStore()
        runtime = _runtime(_chain(_http("POST")), world, config, store)

        record = await runtime.run("w")

        assert record.status == AWAITING_APPROVAL
        assert world.requests == []
        pending = (await store.load(record.run_id)).pending_approval
        assert pending["tool_name"] == "workflow_http"
        assert pending["category"] == "external_side_effect"
        assert URL in pending["args_preview"]
        assert "POST" in pending["args_preview"]

    async def test_a_get_goes_through_without_asking(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _configure(monkeypatch, "supervised")
        runtime = _runtime(
            _chain(_http("GET", json=None)), world, config, InMemoryCheckpointStore()
        )

        record = await runtime.run("w")

        assert record.status == COMPLETED
        assert len(world.requests) == 1

    async def test_approval_runs_the_call_once_on_resume(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _configure(monkeypatch, "supervised")
        store = InMemoryCheckpointStore()
        runtime = _runtime(_chain(_http("POST")), world, config, store)
        paused = await runtime.run("w")

        await _approve(store, paused.run_id, True)
        resumed = await runtime.resume(paused.run_id)

        assert resumed.status == COMPLETED
        assert len(world.requests) == 1
        assert world.requests[0].method == "POST"

    async def test_denial_fails_the_run_and_sends_nothing(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _configure(monkeypatch, "supervised")
        store = InMemoryCheckpointStore()
        runtime = _runtime(_chain(_http("DELETE", json=None)), world, config, store)
        paused = await runtime.run("w")

        await _approve(store, paused.run_id, False)
        resumed = await runtime.resume(paused.run_id)

        assert resumed.status == FAILED
        assert "denied" in (resumed.error or "")
        assert world.requests == []

    async def test_no_checkpoint_store_means_no_channel_and_the_node_fails(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _configure(monkeypatch, "supervised")
        monkeypatch.setattr(
            "baselith.core.orchestration.checkpoint_factory.get_default_checkpoint_store",
            lambda: None,
        )
        runtime = _runtime(_chain(_http("PUT")), world, config, None)

        record = await runtime.run("w")

        assert record.status == FAILED
        assert "approval channel" in (record.error or "")
        assert world.requests == []

    async def test_an_approval_does_not_cover_the_next_write(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _configure(monkeypatch, "supervised")
        store = InMemoryCheckpointStore()
        first = _http("POST", json={"amount": 5})
        second = WorkflowNode(
            id="h2",
            type=NodeType.HTTP,
            label="h2",
            config={"url": URL, "method": "POST", "json": {"amount": 9}},
        )
        runtime = _runtime(_chain(first, second), world, config, store)

        paused = await runtime.run("w")
        await _approve(store, paused.run_id, True)
        again = await runtime.resume(paused.run_id)

        assert again.status == AWAITING_APPROVAL  # the second write asks for itself
        assert [r.content for r in world.requests] == [b'{"amount":5}']

        await _approve(store, paused.run_id, True)
        done = await runtime.resume(paused.run_id)

        assert done.status == COMPLETED
        assert [r.content for r in world.requests] == [
            b'{"amount":5}',
            b'{"amount":9}',
        ], "the approved first write is replayed from the checkpoint, not sent again"

    async def test_a_semi_autonomous_run_still_holds_a_write(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _configure(monkeypatch, "semi_autonomous")
        runtime = _runtime(
            _chain(_http("POST")), world, config, InMemoryCheckpointStore()
        )

        assert (await runtime.run("w")).status == AWAITING_APPROVAL

    async def test_a_fully_autonomous_run_asks_for_nothing(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _configure(monkeypatch, "fully_autonomous")
        store = InMemoryCheckpointStore()
        runtime = _runtime(_chain(_http("POST"), _code()), world, config, store)

        record = await runtime.run("w")

        assert record.status == COMPLETED
        assert len(world.requests) == 1 and len(world.runner.calls) == 1
        assert await store.list_resumable() == []

    async def test_a_gated_http_inside_a_subgraph_is_held_too(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _configure(monkeypatch, "supervised")
        inner = _chain(_http("POST"), wf_id="inner")
        outer = (
            WorkflowBuilder("o").start().subgraph("s", workflow=inner.to_dict()).end()
        ).build()
        outer.id = "w"
        runtime = _runtime(outer, world, config, InMemoryCheckpointStore())

        assert (await runtime.run("w")).status == AWAITING_APPROVAL
        assert world.requests == []


class TestCodeUnderASupervisedRun:
    async def test_the_snippet_waits_for_approval_then_runs_once(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _configure(monkeypatch, "supervised")
        store = InMemoryCheckpointStore()
        runtime = _runtime(_chain(_code(code="print(42)")), world, config, store)

        paused = await runtime.run("w")

        assert paused.status == AWAITING_APPROVAL
        assert world.runner.calls == []
        pending = (await store.load(paused.run_id)).pending_approval
        assert pending["tool_name"] == "workflow_code"
        assert pending["category"] == "mutating"
        assert "print(42)" in pending["args_preview"]

        await _approve(store, paused.run_id, True)
        resumed = await runtime.resume(paused.run_id)

        assert resumed.status == COMPLETED
        assert [c["code"] for c in world.runner.calls] == ["print(42)"]

    async def test_a_semi_autonomous_run_lets_the_sandbox_through(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``mutating`` is not held at that level; a networked sandbox is."""
        config = _configure(monkeypatch, "semi_autonomous")
        runtime = _runtime(_chain(_code()), world, config, InMemoryCheckpointStore())

        assert (await runtime.run("w")).status == COMPLETED

    async def test_a_networked_sandbox_is_an_external_side_effect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from baselith.core.config import sandbox

        monkeypatch.setattr(
            sandbox, "get_sandbox_config", lambda: SimpleNamespace(enable_network=True)
        )
        assert node_category(_code()) == "external_side_effect"

    async def test_the_denied_snippet_never_reaches_the_sandbox(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _configure(monkeypatch, "supervised")
        store = InMemoryCheckpointStore()
        runtime = _runtime(_chain(_code()), world, config, store)
        paused = await runtime.run("w")
        await _approve(store, paused.run_id, False)

        assert (await runtime.resume(paused.run_id)).status == FAILED
        assert world.runner.calls == []


class TestToolNodesUnderTheRunPolicy:
    async def test_an_undeclared_tool_is_held_and_a_read_only_one_is_not(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _configure(monkeypatch, "supervised")
        read = WorkflowNode(
            id="t",
            type=NodeType.TOOL,
            label="t",
            tool_id="act",
            config={"category": "read_only"},
        )
        undeclared = WorkflowNode(id="u", type=NodeType.TOOL, label="u", tool_id="act")

        ok = _runtime(_chain(read), world, config, InMemoryCheckpointStore())
        held = _runtime(_chain(undeclared), world, config, InMemoryCheckpointStore())

        assert (await ok.run("w")).status == COMPLETED
        assert (await held.run("w")).status == AWAITING_APPROVAL
