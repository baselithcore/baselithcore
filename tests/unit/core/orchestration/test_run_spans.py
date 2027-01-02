"""The spans of a run: names that stay few, a true status, and the run's id.

Read from a real OpenTelemetry exporter, because that is what a tracing backend
gets: the in-house span and the exported one are two objects.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from baselith.core.config.swarm import SwarmConfig
from baselith.core.observability.agent_spans import current_agent_id
from baselith.core.observability.tracing import get_tracer
from baselith.core.orchestration.autonomy import ApprovalPendingError
from baselith.core.orchestration.call_keys import split_scoped_name
from baselith.core.orchestration.checkpoint import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    Checkpoint,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_sqlite import SQLiteCheckpointStore
from baselith.core.orchestration.handlers.swarm_handler import SwarmHandler
from baselith.core.orchestration.limits import BudgetExceededError, LoopBudget
from baselith.core.orchestration.mixins._streaming import STREAM_ERROR_MESSAGE
from baselith.core.orchestration.mixins.execution import ExecutionMixin
from baselith.core.orchestration.run_control import RunStoppedError
from baselith.core.reasoning.tot.engine import TreeOfThoughts
from baselith.core.services.llm.exceptions import LLMProviderError

pytestmark = [pytest.mark.unit]

SECRET = "bad key sk-live-SECRET9999 for prompt: my IBAN is DE89"
EARLIER = "00-11111111111111111111111111111111-2222222222222222-01"


@pytest.fixture
def exported(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    """What a collector would receive."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda *a, **k: provider.get_tracer("t"))
    monkeypatch.setattr(
        "baselith.core.observability.tracing._otel_active", lambda: True
    )
    yield exporter


class _Orchestrator(ExecutionMixin):
    """The two entry points over one handler."""

    def __init__(self, handler: Any, store: Any = None) -> None:
        self.memory_manager = None
        self.human_intervention = None
        self.feedback_collector = None
        self.contract_validator = None
        self.checkpoint_store = store
        self._flow_handlers = {"qa": handler}
        self._stream_handlers = {"qa": handler}
        self._memory_write_tasks = set()
        self._memory_write_sem = None

    async def classify_intent_async(self, query: str) -> str:
        return "qa"


class _Handler:
    """Answers, or fails the way it is told to."""

    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome

    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return dict(self.outcome)


class _Streaming(_Handler):
    """Streams *text*, then ends or fails."""

    def __init__(self, outcome: Any, text: str = "part") -> None:
        super().__init__(outcome)
        self.text = text

    async def handle(self, query: str, context: dict[str, Any]) -> Any:  # type: ignore[override]
        if self.text:
            yield self.text
        if isinstance(self.outcome, BaseException):
            raise self.outcome


class _Model:
    async def generate_response(self, prompt: str, **_: Any) -> str:
        with get_tracer("llm-service").start_span("chat fake"):
            return "0.9" if "core" in prompt and "1." not in prompt else "1. think"


class _Reasoning:
    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        found = await TreeOfThoughts(_Model()).solve(
            query, k=1, max_steps=1, strategy="bfs", iterations=1
        )

        async def _search() -> str:
            return "found"

        await context["checkpoint"].run_step(
            "docs/search", {"q": query}, _search, category="read_only"
        )
        return {"response": found["solution"]}


def _agent(exported: InMemorySpanExporter) -> ReadableSpan:
    [span] = [s for s in exported.get_finished_spans() if s.name == "invoke_agent qa"]
    return span


# -- names -------------------------------------------------------------------


async def test_two_questions_produce_the_same_span_names(exported) -> None:
    orchestrator = _Orchestrator(_Reasoning(), InMemoryCheckpointStore())
    names, scopes = [], []
    for question in ("why is the sky blue?", "how tall is Everest?"):
        exported.clear()
        await orchestrator.process(question, {}, "qa")
        spans = exported.get_finished_spans()
        names.append({span.name for span in spans})
        scopes.append(
            {s.attributes["baselith.step.scope"] for s in spans if "tot_" in s.name}
        )

    assert names[0] == names[1]
    assert {"step tot_expand", "step tot_evaluate"} <= names[0]
    # What was in the name is still there to search by.
    assert all(len(found) == 1 for found in scopes)
    assert scopes[0] != scopes[1]


async def test_only_a_tool_is_shown_as_a_tool(exported) -> None:
    await _Orchestrator(_Reasoning(), InMemoryCheckpointStore()).process("q", {}, "qa")
    tools = {
        span.attributes["gen_ai.tool.name"]
        for span in exported.get_finished_spans()
        if span.attributes.get("gen_ai.operation.name") == "execute_tool"
        or "gen_ai.tool.name" in span.attributes
    }
    assert tools == {"docs/search"}


async def test_the_keys_a_resume_replays_by_did_not_move() -> None:
    """Literals on purpose: a run recorded before must find its steps again."""
    manager = CheckpointManager(InMemoryCheckpointStore(), Checkpoint(run_id="r"))

    async def _fn() -> str:
        return "x"

    await manager.scope("tot", {"problem": "p"}).run_step("tot_expand", {"k": 1}, _fn)
    await manager.run_step("search", {"q": "x"}, _fn)
    assert list(manager.checkpoint.steps) == KEYS
    assert [entry["tool"] for entry in manager.checkpoint.trajectory] == [
        KEYS[0].split(":", 1)[1].rsplit(":", 2)[0],
        "search",
    ]


KEYS = [
    "v2:tot:99861058af62:0/tot_expand:a0da1fce57d0e4f9:0",
    "v2:search:a69fbbcf7209c6f6:0",
]


def test_the_scope_of_any_step_is_split_off() -> None:
    manager = CheckpointManager(InMemoryCheckpointStore(), Checkpoint(run_id="r"))
    nested = manager.scope("crew", {"c": 1}).scope("task", {"t": "a/b"})
    assert split_scoped_name(f"{nested.path}/ns/tool") == (nested.path, "ns/tool")
    assert split_scoped_name("step:0123456789ab/tool") == ("step:0123456789ab", "tool")
    assert split_scoped_name("ns/tool") == ("", "ns/tool")
    assert split_scoped_name("workflow:n1") == ("", "workflow:n1")


@pytest.mark.parametrize(
    ("agent_id", "name"),
    [
        ("dynamic_expert_1a2b3c4d", "invoke_agent dynamic"),
        ("virtual_researcher", "invoke_agent Everest Height Expert"),
    ],
    ids=["named by a model", "configured"],
)
async def test_a_swarm_agents_name_is_kept_and_not_always_in_the_span_name(
    exported, monkeypatch, agent_id, name
) -> None:
    handler = SwarmHandler(colony_config=SwarmConfig())
    agent = SimpleNamespace(id=agent_id, name="Everest Height Expert")
    monkeypatch.setattr(
        handler._colony, "submit_task", AsyncMock(return_value=agent_id)
    )
    monkeypatch.setattr(handler._colony, "get_agent", lambda _id: agent)
    monkeypatch.setattr(handler._colony, "complete_task", lambda *a, **k: None)
    monkeypatch.setattr(
        handler, "_execute_with_agent", AsyncMock(return_value="8849 m")
    )

    await handler._execute_subtasks(
        [{"description": "how tall?", "capability": "analysis"}], "q", context={}
    )

    [span] = [
        s
        for s in exported.get_finished_spans()
        if s.attributes.get("gen_ai.operation.name") == "invoke_agent"
    ]
    assert span.name == name
    assert span.attributes["gen_ai.agent.name"] == "Everest Height Expert"
    assert span.attributes["gen_ai.agent.id"] == "core:Everest Height Expert"


# -- status ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        ({"response": SECRET, "error": True}, "run_failed"),
        (
            {"response": "x", "error": True, "error_code": "invalid_request"},
            "invalid_request",
        ),
        (LLMProviderError(SECRET), "provider_unavailable"),
        (ValueError(SECRET), "run_failed"),
        (
            BudgetExceededError("max_iterations", LoopBudget().snapshot()),
            "budget_exceeded",
        ),
    ],
    ids=["returned", "returned-code", "provider", "bug", "budget"],
)
async def test_a_failed_run_leaves_its_agent_in_error(exported, outcome, code) -> None:
    result = await _Orchestrator(_Handler(outcome)).process("q", {}, "qa")
    assert result["error"] is True
    span = _agent(exported)
    assert span.status.status_code is trace.StatusCode.ERROR
    assert span.status.description == code
    assert span.attributes["baselith.run.error_code"] == code
    assert "SECRET" not in span.to_json() and "IBAN" not in span.to_json()


@pytest.mark.parametrize(
    "text", ["a word " * 60, ""], ids=["after text was delivered", "at once"]
)
async def test_a_failed_stream_leaves_its_agent_in_error(exported, text) -> None:
    """Long enough to leave the guard, which holds back the last 128 characters."""
    source = _Orchestrator(_Streaming(LLMProviderError(SECRET), text)).process_stream(
        "q", {}, "qa"
    )
    chunks = [chunk async for chunk in source]
    assert chunks.pop() == STREAM_ERROR_MESSAGE
    assert bool(chunks) is bool(text)
    span = _agent(exported)
    assert span.status.status_code is trace.StatusCode.ERROR
    assert span.status.description == "provider_unavailable"
    assert "SECRET" not in span.to_json()


def _guard(outcome: Any) -> Any:
    """Fails the answer, and lets the notice that replaces it pass."""
    waiting = [outcome]

    async def _output_guard(result: dict[str, Any]) -> dict[str, Any]:
        failure = waiting.pop() if waiting else {}
        if isinstance(failure, BaseException):
            raise failure
        return {**result, **failure}

    return _output_guard


@pytest.mark.parametrize(
    "outcome",
    [RuntimeError(SECRET), {"response": "withheld", "error": True}],
    ids=["guard-raised", "answer-withheld"],
)
async def test_a_run_the_output_guard_failed_is_in_error(
    exported, monkeypatch, outcome
) -> None:
    monkeypatch.setattr(
        "baselith.core.orchestration.guard_pipeline.guard_output_async", _guard(outcome)
    )
    store = InMemoryCheckpointStore()
    await _Orchestrator(_Handler({"response": "fine"}), store).process(
        "q", {}, "qa", run_id="r"
    )
    assert (await store.load("r")).status == STATUS_FAILED
    span = _agent(exported)
    assert span.status.description == "run_failed"
    assert "SECRET" not in span.to_json()


class _FailsToComplete(InMemoryCheckpointStore):
    """Refuses the save of a completed run, and takes every other."""

    async def save(self, checkpoint: Checkpoint) -> None:
        if checkpoint.status == STATUS_COMPLETED:
            raise OSError(SECRET)
        await super().save(checkpoint)


@pytest.mark.parametrize("streamed", [False, True], ids=["process", "stream"])
async def test_a_run_whose_answer_was_not_saved_is_in_error(exported, streamed) -> None:
    store = _FailsToComplete()
    if streamed:
        source = _Orchestrator(_Streaming(None), store).process_stream(
            "q", {}, "qa", run_id="r"
        )
        assert [chunk async for chunk in source][-1] == STREAM_ERROR_MESSAGE
    else:
        await _Orchestrator(_Handler({"response": "fine"}), store).process(
            "q", {}, "qa", run_id="r"
        )
    assert (await store.load("r")).status == STATUS_FAILED
    span = _agent(exported)
    assert span.status.description == "run_failed"
    assert "SECRET" not in span.to_json()


async def test_what_follows_the_handler_is_not_the_agents_work(
    exported, monkeypatch
) -> None:
    """The span stays open for the guard; the agent's identity does not."""
    seen: list[str | None] = []

    async def _output_guard(result: dict[str, Any]) -> dict[str, Any]:
        seen.append(current_agent_id())
        return result

    monkeypatch.setattr(
        "baselith.core.orchestration.guard_pipeline.guard_output_async", _output_guard
    )
    await _Orchestrator(_Handler({"response": "fine"})).process("q", {}, "qa")
    assert seen == [None]


@pytest.mark.parametrize(
    "outcome",
    [
        {"response": "fine"},
        {"response": "Run cancelled.", "error": True, "cancelled": True},
        {"response": "waiting", "error": False, "awaiting_approval": True},
        ApprovalPendingError("run-1", "wire_money", "destructive"),
        RunStoppedError("stopped by an administrator"),
    ],
    ids=["answered", "nested-cancel", "nested-pause", "pause", "stop"],
)
async def test_a_run_that_did_not_fail_is_not_in_error(exported, outcome) -> None:
    await _Orchestrator(_Handler(outcome)).process("q", {}, "qa")
    assert _agent(exported).status.status_code is trace.StatusCode.UNSET


async def test_a_cancelled_run_is_not_in_error(exported) -> None:
    with pytest.raises(asyncio.CancelledError):
        await _Orchestrator(_Handler(asyncio.CancelledError())).process("q", {}, "qa")
    assert _agent(exported).status.status_code is trace.StatusCode.UNSET


# -- the run's id ------------------------------------------------------------


@pytest.mark.parametrize("run_id", ["run-7", None], ids=["given", "generated"])
async def test_the_run_id_is_on_every_span_of_the_run(exported, run_id) -> None:
    store = InMemoryCheckpointStore()
    await _Orchestrator(_Reasoning(), store).process("q", {}, "qa", run_id=run_id)
    with get_tracer("other").start_span("after the run"):
        pass

    by_name = {
        span.name: span.attributes.get("baselith.run.id")
        for span in exported.get_finished_spans()
    }
    assert by_name.pop("after the run") is None
    assert {"invoke_agent qa", "execute_tool docs/search", "chat fake"} <= set(by_name)
    [found] = set(by_name.values())
    assert await store.load(found) is not None
    assert run_id is None or found == run_id


async def test_the_run_id_is_on_the_spans_of_a_stream(exported) -> None:
    store = InMemoryCheckpointStore()
    source = _Orchestrator(_Streaming(None), store).process_stream("q", {}, "qa")
    assert [chunk async for chunk in source] == ["part"]
    assert await store.load(_agent(exported).attributes["baselith.run.id"])


# -- resume ------------------------------------------------------------------


async def _interrupted(store: Any, traceparent: str | None) -> None:
    checkpoint = Checkpoint(run_id="r", query="q", intent="qa", traceparent=traceparent)
    await store.save(checkpoint)


async def test_a_resumed_run_links_to_the_trace_it_left(exported) -> None:
    store = InMemoryCheckpointStore()
    orchestrator = _Orchestrator(_Handler(ValueError("first")), store)
    await orchestrator.process("q", {}, "qa", run_id="r")
    first = _agent(exported)
    exported.clear()

    orchestrator._flow_handlers["qa"] = _Handler({"response": "ok"})
    await orchestrator.process("q", {}, "qa", run_id="r", resume=True)

    second = _agent(exported)
    assert second.context.trace_id != first.context.trace_id
    [link] = second.links
    assert link.context.trace_id == first.context.trace_id
    assert link.context.span_id == first.context.span_id
    # A third attempt would link to this one.
    stored = await store.load("r")
    assert f"{second.context.trace_id:032x}" in stored.traceparent


async def test_a_resumed_stream_links_too(exported) -> None:
    store = InMemoryCheckpointStore()
    await _interrupted(store, EARLIER)
    source = _Orchestrator(_Streaming(None), store).process_stream(
        "q", {}, "qa", run_id="r", resume=True
    )
    assert [chunk async for chunk in source] == ["part"]
    [link] = _agent(exported).links
    assert f"{link.context.trace_id:032x}" == "1" * 32


@pytest.mark.parametrize("recorded", [None, "", "not a traceparent", "00-0-0-01"])
async def test_a_run_with_no_readable_trace_still_resumes(exported, recorded) -> None:
    store = InMemoryCheckpointStore()
    await _interrupted(store, recorded)
    result = await _Orchestrator(_Handler({"response": "ok"}), store).process(
        "q", {}, "qa", run_id="r", resume=True
    )
    assert result["response"] == "ok"
    assert not _agent(exported).links


async def test_a_checkpoint_written_before_the_field_resumes(
    exported, tmp_path
) -> None:
    """From the document on disk, as an earlier release left it."""
    path = tmp_path / "runs.db"
    store = SQLiteCheckpointStore(str(path))
    await _interrupted(store, EARLIER)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE checkpoints SET data = json_remove(data, '$.traceparent')")
    assert (await store.load("r")).traceparent is None

    result = await _Orchestrator(_Handler({"response": "ok"}), store).process(
        "q", {}, "qa", run_id="r", resume=True
    )

    assert result["response"] == "ok"
    span = _agent(exported)
    assert not span.links
    assert f"{span.context.trace_id:032x}" in (await store.load("r")).traceparent


async def test_a_run_without_tracing_keeps_the_trace_it_had() -> None:
    store = InMemoryCheckpointStore()
    await _interrupted(store, EARLIER)
    await _Orchestrator(_Handler({"response": "ok"}), store).process(
        "q", {}, "qa", run_id="r", resume=True
    )
    assert (await store.load("r")).traceparent == EARLIER


async def test_an_attempt_in_the_same_trace_links_nothing(exported) -> None:
    store = InMemoryCheckpointStore()
    orchestrator = _Orchestrator(_Handler({"response": "ok"}), store)
    with trace.get_tracer("t").start_as_current_span("request"):
        await orchestrator.process("q", {}, "qa", run_id="r")
    assert not _agent(exported).links
