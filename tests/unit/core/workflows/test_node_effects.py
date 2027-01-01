"""A node that acts on the outside world acts once per visit.

A run resumed after a crash used to send the request again, and ``retries`` sent
it again after a timeout: the two moments when nobody knows whether the first
one landed.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest

from baselith.core.orchestration import ledger_factory
from baselith.core.orchestration.checkpoint import Checkpoint, CheckpointManager
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.orchestration.idempotency import InMemoryToolLedger
from baselith.core.plugins.result import fail
from baselith.core.workflows import nodes_http
from baselith.core.workflows.builder import (
    NodeType,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
)
from baselith.core.workflows.executor import ExecutionStatus, WorkflowExecutor

pytestmark = pytest.mark.unit

URL = "https://api.example.com/orders"


class _Death(BaseException):
    """The process dies mid-node: nothing in the executor catches it."""


@pytest.fixture(autouse=True)
def ledger(monkeypatch: pytest.MonkeyPatch) -> InMemoryToolLedger:
    shared = InMemoryToolLedger()
    monkeypatch.setattr(ledger_factory, "get_tool_ledger", lambda: shared)
    return shared


@pytest.fixture(autouse=True)
def no_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        nodes_http,
        "resolve_pinned_target",
        lambda url, policy: (url, urlparse(url).hostname),
    )


def _graph(node: WorkflowNode) -> WorkflowDefinition:
    graph = WorkflowDefinition(name="one-effect")
    for each in (
        WorkflowNode(id="start", type=NodeType.START, label="s"),
        node,
        WorkflowNode(id="end", type=NodeType.END, label="e"),
    ):
        graph.add_node(each)
    graph.add_edge(WorkflowEdge(id="1", source_id="start", target_id=node.id))
    graph.add_edge(WorkflowEdge(id="2", source_id=node.id, target_id="end"))
    return graph


def _http(method: str = "POST", *, retries: int = 0) -> WorkflowDefinition:
    return _graph(
        WorkflowNode(
            id="h",
            type=NodeType.HTTP,
            label="h",
            config={"url": URL, "method": method},
            retries=retries,
            retry_backoff=0,
        )
    )


def _tool(*, retries: int = 0, **config: Any) -> WorkflowDefinition:
    return _graph(
        WorkflowNode(
            id="t",
            type=NodeType.TOOL,
            label="t",
            tool_id="charge",
            config={"category": "external_side_effect", **config},
            retries=retries,
            retry_backoff=0,
        )
    )


class _World:
    """The other system: what reached it, and how each answer went."""

    def __init__(self, *answers: Any) -> None:
        self.effects = 0
        self._answers = list(answers)

    def _answer(self) -> Any:
        self.effects += 1
        answer = self._answers.pop(0) if self._answers else "ok"
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def charge(self, _value: Any) -> Any:
        return self._answer()

    def respond(self, _request: httpx.Request) -> httpx.Response:
        answer = self._answer()
        return (
            answer
            if isinstance(answer, httpx.Response)
            else httpx.Response(200, text=str(answer))
        )

    def executor(self) -> WorkflowExecutor:
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.respond))
        return WorkflowExecutor(
            tools={"charge": self.charge}, services={"http_client": client}
        )


async def _manager(store: InMemoryCheckpointStore) -> CheckpointManager:
    loaded = await store.load("wf-run")
    if loaded is None:
        loaded = Checkpoint(run_id="wf-run", query="q")
        await store.save(loaded)
    return CheckpointManager(store, loaded)


GRAPHS: list[Callable[..., WorkflowDefinition]] = [_tool, _http]


@pytest.mark.parametrize("graph", GRAPHS)
async def test_a_run_that_died_mid_call_does_not_repeat_it(
    graph: Callable[..., WorkflowDefinition], ledger: InMemoryToolLedger
) -> None:
    store = InMemoryCheckpointStore()
    world = _World(_Death("killed"))
    with pytest.raises(_Death):
        await world.executor().execute(graph(), "in", checkpoint=await _manager(store))

    resumed = await world.executor().execute(
        graph(), "in", checkpoint=await _manager(store)
    )
    assert world.effects == 1
    assert resumed.status is ExecutionStatus.FAILED
    assert "not re-executed" in (resumed.error or "")
    # Kept as a question for a person, whoever asks next.
    assert [row.status for row in ledger._entries.values()] == ["unknown"]


@pytest.mark.parametrize("graph", GRAPHS)
@pytest.mark.parametrize("durable", [True, False])
async def test_a_lost_answer_is_not_retried(
    graph: Callable[..., WorkflowDefinition], durable: bool
) -> None:
    world = _World(httpx.ReadTimeout("no answer"))
    checkpoint = await _manager(InMemoryCheckpointStore()) if durable else None
    result = await world.executor().execute(
        graph(retries=3), "in", checkpoint=checkpoint
    )
    assert world.effects == 1
    assert result.status is ExecutionStatus.FAILED


@pytest.mark.parametrize("graph", GRAPHS)
async def test_a_request_that_never_left_is_retried(
    graph: Callable[..., WorkflowDefinition],
) -> None:
    world = _World(httpx.ConnectError("refused"))
    result = await world.executor().execute(
        graph(retries=1), "in", checkpoint=await _manager(InMemoryCheckpointStore())
    )
    assert world.effects == 2
    assert result.status is ExecutionStatus.COMPLETED


@pytest.mark.parametrize(
    "graph",
    [
        _tool(retries=1, category="read_only"),
        _tool(retries=1, idempotent=True),
        _http("GET", retries=1),
        _http("PUT", retries=1),
        _http("DELETE", retries=1),
    ],
    ids=["tool-read", "tool-idempotent", "get", "put", "delete"],
)
async def test_a_call_that_may_be_repeated_still_is(graph: WorkflowDefinition) -> None:
    world = _World(httpx.ReadTimeout("no answer"))
    result = await world.executor().execute(
        graph, "in", checkpoint=await _manager(InMemoryCheckpointStore())
    )
    assert world.effects == 2
    assert result.status is ExecutionStatus.COMPLETED


@pytest.mark.parametrize("graph", GRAPHS)
async def test_a_call_that_landed_is_replayed_when_the_visit_was_not_recorded(
    graph: Callable[..., WorkflowDefinition], ledger: InMemoryToolLedger
) -> None:
    """Dead between the effect and the checkpoint write: the smaller window."""
    store = InMemoryCheckpointStore()
    world = _World("receipt-1")
    first = await world.executor().execute(
        graph(), "in", checkpoint=await _manager(store)
    )
    assert first.status is ExecutionStatus.COMPLETED

    lost = await store.load("wf-run")
    assert lost is not None
    lost.steps.clear()
    lost.completed_steps = 0
    again = await world.executor().execute(
        graph(), "in", checkpoint=CheckpointManager(store, lost)
    )
    assert world.effects == 1
    assert again.output == first.output


async def test_a_reported_failure_leaves_the_call_free(
    ledger: InMemoryToolLedger,
) -> None:
    """A tool that answers "it failed" said so: a resume may ask again."""
    store = InMemoryCheckpointStore()
    world = _World(fail("card declined"), "receipt")
    await world.executor().execute(_tool(), "in", checkpoint=await _manager(store))
    lost = await store.load("wf-run")
    assert lost is not None
    lost.steps.clear()
    lost.completed_steps = 0
    await world.executor().execute(
        _tool(), "in", checkpoint=CheckpointManager(store, lost)
    )
    assert world.effects == 2


async def test_two_runs_are_two_effects(ledger: InMemoryToolLedger) -> None:
    world = _World()
    for run_id in ("a", "b"):
        manager = CheckpointManager(
            InMemoryCheckpointStore(), Checkpoint(run_id=run_id, query="q")
        )
        result = await world.executor().execute(_http(), "in", checkpoint=manager)
        assert result.status is ExecutionStatus.COMPLETED
    assert world.effects == 2
