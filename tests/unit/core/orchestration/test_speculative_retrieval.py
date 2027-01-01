"""Speculative retrieval: search while the intent is still being classified.

``CHAT_SPECULATIVE_RETRIEVAL`` (off by default) starts the default intent's
query embedding and vector search the moment the request arrives, in parallel
with the classifier. The result is used only when the intent resolves to that
handler; in every other outcome (another intent, an error, the client leaving)
the search is cancelled and awaited, and nothing is left running.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.orchestration.handlers.rag_stream import StandardRagStreamHandler
from baselith.core.orchestration.mixins._streaming import STREAM_ERROR_MESSAGE
from baselith.core.orchestration.orchestrator import Orchestrator

_SPECULATIVE = "baselith.core.orchestration.mixins._speculative.get_chat_config"


class _Embedder:
    async def encode(self, query: str) -> list[float]:
        return [0.1, 0.2]


class _Store:
    """Vector store that logs every search into a shared event list."""

    def __init__(self, events: list[str], *, block: bool = False) -> None:
        self.events = events
        self.block = block
        self.calls = 0
        self.cancelled = False
        self.started = asyncio.Event()

    async def search(self, **kwargs: Any) -> list[Any]:
        self.calls += 1
        self.events.append("search")
        self.started.set()
        if self.block:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        await asyncio.sleep(0)
        return [
            SimpleNamespace(
                document=SimpleNamespace(
                    id="d1", content="Rome is the capital.", metadata={"source": "s"}
                )
            )
        ]


class _LLM:
    async def generate_response_stream(
        self, prompt: str, **kwargs: Any
    ) -> AsyncIterator[str]:
        yield "answer"


class _OtherStream:
    async def handle(self, query: str, context: dict[str, Any]) -> AsyncIterator[str]:
        yield "other"


def _config() -> Any:
    return SimpleNamespace(
        enable_reranking=False, final_top_k=3, initial_search_k=3, embedder_model="m"
    )


def _orchestrator(
    monkeypatch: pytest.MonkeyPatch,
    store: _Store,
    events: list[str],
    *,
    intent: str = "qa_docs",
    classify_delay: float = 0.01,
    classify_error: Exception | None = None,
) -> Orchestrator:
    orch = Orchestrator()
    handler = StandardRagStreamHandler(
        vector_store=store, llm_service=_LLM(), config=_config(), embedder=_Embedder()
    )
    orch._stream_handlers["qa_docs"] = handler
    orch._stream_handlers["other"] = _OtherStream()

    async def classify(query: str) -> str:
        events.append("classify")
        await asyncio.sleep(classify_delay)
        events.append("classified")
        if classify_error is not None:
            raise classify_error
        return intent

    monkeypatch.setattr(orch, "classify_intent_async", classify)
    return orch


def _flag(monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    monkeypatch.setattr(_SPECULATIVE, lambda: SimpleNamespace(speculative_retrieval=on))


async def _drain(orch: Orchestrator, query: str = "capital of Italy?", **ctx: Any):
    return [c async for c in orch.process_stream(query, dict(ctx))]


def _stray_tasks() -> set[asyncio.Task[Any]]:
    """Speculative searches still alive. (The event bus runs its own fire-and-forget
    emit tasks after a flow completes; those are not this feature's.)"""
    return {
        t
        for t in asyncio.all_tasks()
        if t is not asyncio.current_task() and t.get_name() == "speculative-retrieval"
    }


@pytest.mark.asyncio
async def test_the_intent_matching_the_prefetch_uses_it_without_a_second_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    store = _Store(events)
    orch = _orchestrator(monkeypatch, store, events)
    _flag(monkeypatch, True)

    out = await _drain(orch)

    assert "answer" in "".join(out)
    assert store.calls == 1
    assert not _stray_tasks()


@pytest.mark.asyncio
async def test_the_search_starts_before_the_classifier_has_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    orch = _orchestrator(monkeypatch, _Store(events), events, classify_delay=0.05)
    _flag(monkeypatch, True)

    await _drain(orch)

    # The search ran during the classifier's wait, not after it.
    assert events == ["classify", "search", "classified"]


@pytest.mark.asyncio
async def test_another_intent_cancels_the_search_and_leaks_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    store = _Store(events, block=True)
    orch = _orchestrator(monkeypatch, store, events, intent="other")
    _flag(monkeypatch, True)

    out = await _drain(orch)

    assert out == ["other"]
    assert store.calls == 1 and store.cancelled
    assert not _stray_tasks()


@pytest.mark.asyncio
async def test_a_classifier_failure_cancels_the_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    store = _Store(events, block=True)
    orch = _orchestrator(
        monkeypatch, store, events, classify_error=RuntimeError("classifier down")
    )
    _flag(monkeypatch, True)

    with pytest.raises(RuntimeError):
        await _drain(orch)

    assert store.cancelled
    assert not _stray_tasks()


@pytest.mark.asyncio
async def test_a_client_that_leaves_during_classification_cancels_the_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    store = _Store(events, block=True)
    orch = _orchestrator(monkeypatch, store, events, classify_delay=30)
    _flag(monkeypatch, True)

    consumer = asyncio.ensure_future(_drain(orch))
    await store.started.wait()
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer

    assert store.cancelled
    assert not _stray_tasks()


@pytest.mark.asyncio
async def test_closing_the_stream_early_leaves_no_task_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    orch = _orchestrator(monkeypatch, _Store(events), events)
    _flag(monkeypatch, True)

    stream = orch.process_stream("capital of Italy?", {})
    await stream.__anext__()
    await stream.aclose()

    assert not _stray_tasks()


@pytest.mark.asyncio
async def test_flag_off_keeps_todays_call_sequence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    store = _Store(events)
    orch = _orchestrator(monkeypatch, store, events)
    _flag(monkeypatch, False)
    started: list[str] = []
    handler = orch._stream_handlers["qa_docs"]
    original = handler.prefetch

    async def spy(*args: Any, **kwargs: Any) -> Any:
        started.append("prefetch")
        return await original(*args, **kwargs)

    monkeypatch.setattr(handler, "prefetch", spy)

    await _drain(orch)

    # Classification finishes, and only then does the search start.
    assert events == ["classify", "classified", "search"]
    assert started == [] and store.calls == 1


@pytest.mark.asyncio
async def test_rag_only_pins_the_intent_so_nothing_is_speculated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    store = _Store(events)
    orch = _orchestrator(monkeypatch, store, events)
    _flag(monkeypatch, True)

    await _drain(orch, rag_only=True)

    assert events == ["search"]  # no classification, one search
    assert store.calls == 1


@pytest.mark.asyncio
async def test_an_explicit_intent_is_not_speculated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    store = _Store(events)
    orch = _orchestrator(monkeypatch, store, events)
    _flag(monkeypatch, True)

    out = [c async for c in orch.process_stream("q", {}, intent="qa_docs")]

    assert "answer" in "".join(out)
    assert events == ["search"] and store.calls == 1


@pytest.mark.asyncio
async def test_a_failed_prefetch_answers_like_a_failed_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    store = _Store(events)

    async def broken(**kwargs: Any) -> list[Any]:
        raise ConnectionError("vector store down")

    monkeypatch.setattr(store, "search", broken)
    orch = _orchestrator(monkeypatch, store, events)
    _flag(monkeypatch, True)

    out = await _drain(orch)

    assert out == [STREAM_ERROR_MESSAGE]


@pytest.mark.asyncio
async def test_a_handler_without_prefetch_is_never_speculated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    orch = _orchestrator(monkeypatch, _Store(events), events)
    orch._stream_handlers["qa_docs"] = _OtherStream()
    _flag(monkeypatch, True)

    assert await _drain(orch) == ["other"]
    assert not _stray_tasks()


@pytest.mark.asyncio
async def test_the_prefetch_belongs_to_one_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second request does not see the first one's search result."""
    events: list[str] = []
    store = _Store(events)
    orch = _orchestrator(monkeypatch, store, events)
    _flag(monkeypatch, True)

    await _drain(orch, "first question")
    await _drain(orch, "second question")

    assert store.calls == 2


@pytest.mark.asyncio
async def test_a_failure_to_start_the_prefetch_never_fails_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    store = _Store(events)
    orch = _orchestrator(monkeypatch, store, events)
    _flag(monkeypatch, True)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("cannot start")

    monkeypatch.setattr("baselith.core.orchestration.mixins._speculative._start", boom)

    out = await _drain(orch)

    assert "answer" in "".join(out)  # served by an ordinary search
    assert store.calls == 1


@pytest.mark.asyncio
async def test_an_unbound_tenant_under_strict_isolation_does_not_break_the_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from baselith.core import context as tenant_ctx

    def unbound() -> str:
        raise tenant_ctx.TenantContextError("no tenant bound")

    monkeypatch.setattr(tenant_ctx, "get_current_tenant_id", unbound)
    events: list[str] = []
    orch = _orchestrator(monkeypatch, _Store(events), events)
    _flag(monkeypatch, True)

    assert "answer" in "".join(await _drain(orch))


class _RewritingLLM(_LLM):
    """The answer stream plus the one-line rewrite call of ``CHAT_QUERY_CONDENSATION=llm``."""

    def __init__(self) -> None:
        self.rewrites = 0

    async def generate_response(self, prompt: Any, **kwargs: Any) -> str:
        self.rewrites += 1
        return "capital of Italy"


def _llm_mode_orchestrator(
    monkeypatch: pytest.MonkeyPatch, store: _Store, llm: _LLM, events: list[str]
) -> Orchestrator:
    orch = _orchestrator(monkeypatch, store, events)
    config = SimpleNamespace(
        **vars(_config()),
        query_condensation="llm",
        query_condensation_model="",
        query_condensation_timeout_seconds=5.0,
    )
    orch._stream_handlers["qa_docs"] = StandardRagStreamHandler(
        vector_store=store, llm_service=llm, config=config, embedder=_Embedder()
    )
    return orch


@pytest.mark.asyncio
async def test_a_follow_up_in_llm_mode_is_not_searched_before_the_intent_is_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The search text of this turn is written by a model. A prefetch that the
    # request then cancels would have paid for that call, so the search waits
    # for the classifier and runs once, rewritten once.
    events: list[str] = []
    store, llm = _Store(events), _RewritingLLM()
    orch = _llm_mode_orchestrator(monkeypatch, store, llm, events)
    _flag(monkeypatch, True)

    out = await _drain(
        orch, "and the capital?", history_text="User: Italy?\nAssistant: A country."
    )

    assert "answer" in "".join(out)
    assert events.index("classified") < events.index("search")
    assert store.calls == 1
    assert llm.rewrites == 1
    assert not _stray_tasks()


@pytest.mark.asyncio
async def test_a_first_turn_in_llm_mode_is_still_prefetched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    store, llm = _Store(events), _RewritingLLM()
    orch = _llm_mode_orchestrator(monkeypatch, store, llm, events)
    _flag(monkeypatch, True)

    await _drain(orch, "capital of Italy?")

    assert events.index("search") < events.index("classified")
    assert store.calls == 1
    assert llm.rewrites == 0
