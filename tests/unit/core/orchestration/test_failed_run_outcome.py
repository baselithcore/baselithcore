"""A run that failed is recorded, reported and retried as failed.

With the model provider down, several built-in handlers used to turn the error
into text and return it as an answer: the checkpoint was closed ``completed``,
and a retry under the same run id got the error text back as the recorded
answer, without calling the model again.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.orchestration import BUILTIN_INTENTS
from baselith.core.orchestration.checkpoint import STATUS_COMPLETED, STATUS_FAILED
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.orchestration.limits import BudgetExceededError, LoopLimits
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.orchestration.run_events import EventType
from baselith.core.orchestration.run_failure import (
    BUDGET_EXCEEDED,
    INVALID_REQUEST,
    PROVIDER_UNAVAILABLE,
    RUN_ERROR_CODE_KEY,
    RUN_FAILED,
    failure_code,
)
from baselith.core.orchestration.run_ids import process_with_stable_run_id
from baselith.core.plugins.registry import PluginRegistry
from baselith.core.services.llm.exceptions import LLMProviderError

_TERMINAL = {EventType.RESPONSE_FINAL, EventType.ERROR}


class _Down:
    """A model service whose every call fails like an unreachable provider."""

    def __init__(self, error: Exception | None = None) -> None:
        self.calls = 0
        self.error = error or LLMProviderError("provider 503")
        self.provider = None
        self.config = None

    async def _fail(self, *_: Any, **__: Any) -> Any:
        self.calls += 1
        raise self.error

    generate = generate_response = generate_messages = generate_typed = _fail
    generate_with_image = analyze_image = _fail

    async def generate_response_stream(self, *_: Any, **__: Any) -> Any:
        await self._fail()
        yield ""  # pragma: no cover


class _Vision:
    def __init__(self, llm: _Down) -> None:
        self._llm = llm

    def __getattr__(self, _name: str) -> Any:
        return self._llm._fail


class _Hit:
    score = 0.9

    class document:
        id = "d1"
        content = "the budget is in the ledger"
        metadata: dict[str, Any] = {"source": "ledger.md"}


class _Store:
    async def search(self, **_: Any) -> list[Any]:
        return [_Hit()]


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str | None, Any]]:
    seen: list[tuple[str | None, Any]] = []

    def _publish(run_id: str | None, kind: Any, data: Any = None) -> None:
        seen.append((run_id, kind))

    from baselith.core.orchestration.mixins import (
        _failure_paths,
        _streaming,
        execution,
    )

    for module in (_failure_paths, execution, _streaming):
        monkeypatch.setattr(module, "publish_run_event", _publish)
    return seen


def _orchestrator(
    monkeypatch: pytest.MonkeyPatch, llm: _Down, store: Any, **kwargs: Any
) -> Orchestrator:
    """The real orchestrator and handlers over a provider that is down."""
    monkeypatch.setattr("baselith.core.services.llm.get_llm_service", lambda: llm)
    orchestrator = Orchestrator(
        plugin_registry=PluginRegistry(), checkpoint_store=store, **kwargs
    )

    class _Embedder:
        async def encode(self, *_: Any, **__: Any) -> Any:
            import numpy as np

            return np.zeros(3)

    for handlers in (orchestrator._flow_handlers, orchestrator._stream_handlers):
        for handler in handlers.values():
            handler = getattr(handler, "_rag", handler)
            for name, value in {
                "_llm_service": llm,
                "vision_service": _Vision(llm),
                "_embedder": _Embedder(),
                "_vector_store": _Store(),
            }.items():
                if name in vars(handler):
                    setattr(handler, name, value)
    return orchestrator


def _context(intent: str) -> dict[str, Any]:
    image = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    return {"intent": intent, "image_data": [image]}


@pytest.mark.parametrize("intent", BUILTIN_INTENTS)
async def test_a_dead_provider_fails_the_run_and_a_retry_runs_again(
    intent: str, monkeypatch: pytest.MonkeyPatch, events: list[tuple[str | None, Any]]
) -> None:
    llm = _Down()
    store = InMemoryCheckpointStore()
    orchestrator = _orchestrator(monkeypatch, llm, store)

    first = await process_with_stable_run_id(
        orchestrator, "compare the two plans", _context(intent), "r1"
    )

    assert first["error"] is True
    assert first["error_code"] == PROVIDER_UNAVAILABLE
    checkpoint = await store.load("r1")
    assert checkpoint is not None and checkpoint.status == STATUS_FAILED
    assert (checkpoint.error or "").startswith(PROVIDER_UNAVAILABLE)
    assert [kind for run, kind in events if run == "r1" and kind in _TERMINAL] == [
        EventType.ERROR
    ]
    calls = llm.calls
    assert calls > 0

    second = await process_with_stable_run_id(
        orchestrator, "compare the two plans", _context(intent), "r1"
    )

    assert second["error"] is True and not second.get("replayed")
    assert llm.calls > calls, "the retry answered without asking the model"


@pytest.mark.parametrize("intent", BUILTIN_INTENTS)
@pytest.mark.parametrize("owner", ["limits", "middleware", "llm", "quotas"])
async def test_a_spent_budget_is_a_budget_failure_on_every_intent(
    intent: str, owner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Four layers own a cap and each has an exception class of its own."""
    store = InMemoryCheckpointStore()
    error = _budget_error(owner)
    orchestrator = _orchestrator(monkeypatch, _Down(error), store)

    result = await orchestrator.process(
        "compare the two plans", _context(intent), intent, run_id="r1"
    )

    assert result["error"] is True and result["error_code"] == BUDGET_EXCEEDED
    checkpoint = await store.load("r1")
    assert checkpoint is not None and checkpoint.status == STATUS_FAILED
    assert (checkpoint.error or "").startswith(BUDGET_EXCEEDED)


def _budget_error(owner: str) -> Exception:
    if owner == "limits":
        from baselith.core.orchestration.limits import LoopBudget

        return BudgetExceededError("token cap", LoopBudget(LoopLimits()).snapshot())
    if owner == "middleware":
        from baselith.core.middleware.cost_control import BudgetExceededError as Error
    elif owner == "llm":
        from baselith.core.services.llm.exceptions import (  # type: ignore[assignment]
            BudgetExceededError as Error,
        )
    else:
        from baselith.core.quotas.cost_budgets import CostBudgetExceededError

        error = CostBudgetExceededError.__new__(CostBudgetExceededError)
        Exception.__init__(error, "tenant budget")
        return error
    return Error("limit 10000/10000")


async def test_an_intent_without_a_handler_ends_its_run(
    monkeypatch: pytest.MonkeyPatch, events: list[tuple[str | None, Any]]
) -> None:
    store = InMemoryCheckpointStore()
    orchestrator = _orchestrator(monkeypatch, _Down(), store)

    result = await orchestrator.process("q", {}, "retired", run_id="r1")

    assert result["error"] is True and result["error_code"] == RUN_FAILED
    checkpoint = await store.load("r1")
    assert checkpoint is not None and checkpoint.status == STATUS_FAILED
    assert ("r1", EventType.ERROR) in events


@pytest.mark.parametrize("intent", ["vision_analysis", "multimodal_reasoning"])
async def test_a_request_without_its_image_is_not_a_service_failure(
    intent: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    orchestrator = _orchestrator(monkeypatch, _Down(), InMemoryCheckpointStore())
    result = await orchestrator.process("what is this?", {}, intent, run_id="r1")
    assert result["error"] is True and result["error_code"] == INVALID_REQUEST


async def test_a_failed_answer_is_not_remembered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: list[Any] = []
    orchestrator = _orchestrator(monkeypatch, _Down(), InMemoryCheckpointStore())
    monkeypatch.setattr(
        orchestrator, "_schedule_memory_write", lambda *args, **_: written.append(args)
    )
    result = await orchestrator.process(
        "q", _context("qa_docs"), "qa_docs", run_id="r1"
    )
    assert result["error"] is True
    assert written == []


@pytest.mark.parametrize(
    ("error", "code", "refusal"),
    [
        (LLMProviderError("down"), PROVIDER_UNAVAILABLE, "[ERROR]"),
        (_budget_error("middleware"), BUDGET_EXCEEDED, "Request aborted"),
    ],
)
async def test_a_failed_stream_names_its_failure(
    error: Exception,
    code: str,
    refusal: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryCheckpointStore()
    orchestrator = _orchestrator(monkeypatch, _Down(error), store)
    context: dict[str, Any] = {}

    out = [
        chunk
        async for chunk in orchestrator.process_stream(
            "where is the budget", context, "qa_docs", run_id="r1"
        )
    ]

    assert refusal in out[-1]
    assert "10000" not in "".join(out), "a configured threshold reached the client"
    assert context[RUN_ERROR_CODE_KEY] == code
    checkpoint = await store.load("r1")
    assert checkpoint is not None and checkpoint.status == STATUS_FAILED


async def test_a_partial_swarm_still_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """One failed sub-task is reported; the answer comes from the others."""
    import json as jsonlib

    class _Flaky(_Down):
        async def generate_response(
            self, prompt: str, *_: Any, json: bool = False, **__: Any
        ) -> str:
            if json:
                return jsonlib.dumps(
                    [
                        {"description": "good part", "capability": "research"},
                        {"description": "bad part", "capability": "analysis"},
                    ]
                )
            if prompt.startswith("Synthesize"):
                assert "provider 503" not in prompt
                return "merged"
            if "bad part" in prompt:
                raise self.error
            return "found it"

    store = InMemoryCheckpointStore()
    orchestrator = _orchestrator(monkeypatch, _Flaky(), store)

    result = await orchestrator.process("q", {}, "collaborative_task", run_id="r1")

    assert result["response"] == "merged" and not result.get("error")
    assert [r["success"] for r in result["sub_results"]] == [True, False]
    assert result["metadata"]["failed_subtasks"] == 1
    checkpoint = await store.load("r1")
    assert checkpoint is not None and checkpoint.status == STATUS_COMPLETED


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (TimeoutError(), PROVIDER_UNAVAILABLE),
        (ConnectionError("x"), PROVIDER_UNAVAILABLE),
        (ValueError("x"), RUN_FAILED),
    ],
)
def test_failure_codes(exc: Exception, code: str) -> None:
    assert failure_code(exc) == code
    wrapper = RuntimeError("wrapped")
    wrapper.__cause__ = exc
    assert failure_code(wrapper) == code
