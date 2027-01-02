"""A run keeps the ids and scores of what it was given to read, never the text."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.memory.types import MemoryItem, MemoryType
from baselith.core.orchestration.checkpoint import InMemoryCheckpointStore
from baselith.core.orchestration.handlers.rag import StandardRagHandler
from baselith.core.orchestration.handlers.rag_stream import StandardRagStreamHandler
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.orchestration.run_report import explain_run

pytestmark = pytest.mark.unit

MEMORY = MemoryItem(
    id="m-1", content="SECRET memory", memory_type=MemoryType.LONG_TERM, score=0.75
)


class _Memory:
    async def recall(self, query: str, limit: int = 5) -> list[Any]:
        return [MEMORY]

    def get_context(self, max_tokens: int = 0) -> str:
        return ""


def _found() -> tuple[list[Any], str, list[Any]]:
    document = SimpleNamespace(id="doc-1", content="SECRET text", metadata={})
    return [SimpleNamespace(document=document, score=0.5)], "SECRET text", []


class _Model:
    async def generate_response(self, **_: Any) -> str:
        return "answer"

    async def generate_response_stream(self, **_: Any) -> AsyncIterator[str]:
        yield "answer"


class _Retrieves(StandardRagHandler):
    """The real handler over a search that always finds one document."""

    embedder = object()
    llm_service = _Model()
    config = SimpleNamespace(enable_reranking=False)

    def __init__(self) -> None:
        """No services to resolve: the class attributes stand in for them."""

    async def retrieve(self, query: str, context: dict[str, Any]) -> Any:
        return _found()


class _Answers:
    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        return {"response": "answer"}


class _Streams:
    async def handle(self, query: str, context: dict[str, Any]) -> AsyncIterator[str]:
        yield "answer"


def _streaming_rag() -> StandardRagStreamHandler:
    handler = StandardRagStreamHandler.__new__(StandardRagStreamHandler)
    handler._rag = _Retrieves()
    return handler


async def _references(monkeypatch: pytest.MonkeyPatch, handler: Any) -> Any:
    store = InMemoryCheckpointStore()
    orchestrator = Orchestrator(checkpoint_store=store)
    orchestrator.memory_manager = _Memory()  # type: ignore[assignment]
    monkeypatch.setattr(orchestrator, "_schedule_memory_write", lambda *_: None)
    if isinstance(handler, _Streams | StandardRagStreamHandler):
        orchestrator._stream_handlers["s"] = handler
        source = orchestrator.process_stream("q", {}, intent="s", run_id="run-1")
        assert "".join([chunk async for chunk in source])
    else:
        orchestrator._flow_handlers["s"] = handler
        await orchestrator.process("q", {}, intent="s", run_id="run-1")
    stored = await store.load("run-1")
    assert stored is not None and "SECRET" not in str(stored.notes)
    return explain_run(stored)["references"]


@pytest.mark.parametrize("handler", [_Answers, _Streams])
async def test_recalled_memories(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    found = await _references(monkeypatch, handler())
    assert found == {"memories": [{"id": "m-1", "score": 0.75}]}


@pytest.mark.parametrize("handler", [_Retrieves, _streaming_rag])
async def test_retrieved_documents(
    monkeypatch: pytest.MonkeyPatch, handler: Any
) -> None:
    found = await _references(monkeypatch, handler())
    assert found["documents"] == [{"id": "doc-1", "score": 0.5}]
