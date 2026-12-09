"""A stream handler that does not read recalled memory does not pay for the recall.

Recall is an embedding plus a vector search, awaited ahead of the first token,
and it fills ``context["memory_context"]`` / ``["recent_history"]``. The
built-in retrieval handlers build their prompt from retrieved chunks and the
chat history and never read either key, so they say so
(``consumes_memory_context = False``) and the recall is skipped. A handler that
says nothing, or says ``True``, gets the recall exactly as before.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from baselith.core.orchestration.handlers.rag import StandardRagHandler
from baselith.core.orchestration.handlers.rag_stream import StandardRagStreamHandler
from baselith.core.orchestration.mixins._context_assembly import (
    consumes_memory_context,
)
from baselith.core.orchestration.orchestrator import Orchestrator


class _Memory:
    def __init__(self) -> None:
        self.recalls = 0
        self.contexts = 0

    async def recall(self, query: str, limit: int = 5) -> list[Any]:
        self.recalls += 1
        return []

    def get_context(self, max_tokens: int = 0) -> str:
        self.contexts += 1
        return ""


class _Stream:
    def __init__(self, **attrs: Any) -> None:
        for name, value in attrs.items():
            setattr(self, name, value)
        self.saw: dict[str, Any] = {}

    async def handle(self, query: str, context: dict[str, Any]) -> AsyncIterator[str]:
        self.saw = dict(context)
        yield "ok"


def _orchestrator(
    monkeypatch: pytest.MonkeyPatch, handler: Any, memory: _Memory
) -> Orchestrator:
    orch = Orchestrator()
    orch.memory_manager = memory  # type: ignore[assignment]
    orch._stream_handlers["s"] = handler
    monkeypatch.setattr(orch, "_schedule_memory_write", lambda *a: None)

    async def classify(query: str) -> str:
        return "s"

    monkeypatch.setattr(orch, "classify_intent_async", classify)
    return orch


@pytest.mark.asyncio
async def test_a_handler_that_says_it_does_not_read_memory_skips_the_recall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory = _Memory()
    handler = _Stream(consumes_memory_context=False)
    orch = _orchestrator(monkeypatch, handler, memory)

    assert [c async for c in orch.process_stream("q")] == ["ok"]

    assert memory.recalls == 0 and memory.contexts == 0
    assert "memory_context" not in handler.saw


@pytest.mark.asyncio
@pytest.mark.parametrize("attrs", [{}, {"consumes_memory_context": True}])
async def test_every_other_handler_still_gets_the_recall(
    monkeypatch: pytest.MonkeyPatch, attrs: dict[str, Any]
) -> None:
    memory = _Memory()
    handler = _Stream(**attrs)
    orch = _orchestrator(monkeypatch, handler, memory)

    assert [c async for c in orch.process_stream("q")] == ["ok"]

    assert memory.recalls == 1 and memory.contexts == 1
    assert "memory_context" in handler.saw and "recent_history" in handler.saw


@pytest.mark.asyncio
async def test_a_skipped_recall_does_not_skip_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writes: list[tuple[Any, ...]] = []
    memory = _Memory()
    orch = _orchestrator(monkeypatch, _Stream(consumes_memory_context=False), memory)
    monkeypatch.setattr(orch, "_schedule_memory_write", lambda *a: writes.append(a))

    _ = [c async for c in orch.process_stream("q")]

    assert len(writes) == 1  # what the conversation said is still remembered


def test_the_builtin_retrieval_handlers_do_not_read_memory() -> None:
    assert consumes_memory_context(StandardRagStreamHandler()) is False
    assert consumes_memory_context(StandardRagHandler()) is False


@pytest.mark.parametrize(
    ("handler", "expected"),
    [
        (object(), True),
        (_Stream(consumes_memory_context=True), True),
        (_Stream(consumes_memory_context=False), False),
        (_Stream(consumes_memory_context="no"), True),  # only a real False opts out
        (None, True),
    ],
)
def test_only_an_explicit_false_opts_out(handler: Any, expected: bool) -> None:
    assert consumes_memory_context(handler) is expected
