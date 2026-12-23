"""Which answered messages are read: sync, streamed, named runs, queued runs."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from baselith.core.config.overrides import override_config
from baselith.core.models.chat import ChatRequest
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.services.chat.service import ChatService, ChatServiceConfig
from baselith.core.services.user_memory import background
from tests.unit.core.services.user_memory.conftest import settings


@pytest.fixture
def read(monkeypatch, ann):
    """The messages handed over for learning."""
    messages: list[tuple[str, str | None]] = []

    def schedule(message, conversation_id=None, *, said_at=None):
        assert said_at is not None
        messages.append((message, conversation_id))

    monkeypatch.setattr(background, "schedule_learning", schedule)
    with override_config(settings()):
        yield messages


def _chat(agent: Any) -> ChatService:
    service = ChatService(config=ChatServiceConfig(history_enabled=False))
    service._agent = agent
    return service


async def test_an_answered_message_is_read(read) -> None:
    agent = MagicMock()
    agent.process = AsyncMock(return_value={"response": "hi"})
    await _chat(agent).handle_chat_async(
        ChatRequest(query="I am a pilot", conversation_id="c1")
    )
    assert read == [("I am a pilot", "c1")]


async def test_a_failed_answer_is_not(read) -> None:
    agent = MagicMock()
    agent.process = AsyncMock(return_value={"response": "x", "error": True})
    await _chat(agent).handle_chat_async(ChatRequest(query="I am a pilot"))
    assert read == []


async def test_nothing_is_loaded_while_off(read) -> None:
    agent = MagicMock()
    agent.process = AsyncMock(return_value={"response": "hi"})
    with override_config(settings(USER_MEMORY_ENABLED=False)):
        await _chat(agent).handle_chat_async(ChatRequest(query="I am a pilot"))
    assert read == []


class _Words:
    async def handle(self, query: str, context: dict[str, Any]) -> Any:
        for word in ("the ", "answer"):
            yield word


@pytest.fixture
def streaming(monkeypatch) -> ChatService:
    orchestrator = Orchestrator(checkpoint_store=InMemoryCheckpointStore())
    orchestrator._stream_handlers["s"] = _Words()

    async def classify(query: str) -> str:
        return "s"

    monkeypatch.setattr(orchestrator, "classify_intent_async", classify)
    return _chat(orchestrator)


async def test_a_stream_is_read_once_it_ends(read, streaming) -> None:
    stream = await streaming.handle_chat_stream_async(ChatRequest(query="I am a pilot"))
    async for _ in stream:
        assert read == []
    assert read == [("I am a pilot", None)]


async def test_an_abandoned_stream_is_not_read(read, streaming) -> None:
    stream = await streaming.handle_chat_stream_async(ChatRequest(query="I am a pilot"))
    await anext(stream)
    await stream.aclose()
    assert read == []


async def test_a_named_run_is_read_once_however_often_replayed(read, streaming) -> None:
    request = ChatRequest(query="I am a pilot")
    for mode in ("fresh", "replayed"):
        stream = await streaming.handle_chat_stream_async(request, run_id="chat-1")
        assert stream.mode == mode
        assert "".join([c async for c in stream]) == "the answer"
    assert read == [("I am a pilot", None)]


@pytest.mark.parametrize("enabled", [True, False])
def test_a_queued_run_finishes_reading_before_its_loop_closes(
    monkeypatch, enabled
) -> None:
    from baselith.core.task_queue.jobs import agent_run

    events: list[str] = []

    async def chat(req: Any, **_: Any) -> Any:
        async def later() -> None:
            await asyncio.sleep(0.02)
            events.append("learned")

        task = asyncio.create_task(later())
        background._tasks.add(task)
        task.add_done_callback(background._tasks.discard)
        return SimpleNamespace(answer="a", metadata={})

    tracker = MagicMock()
    tracker.mark_completed.side_effect = lambda *a, **k: events.append("completed")
    monkeypatch.setattr(agent_run, "_handle_chat", chat)
    monkeypatch.setattr(agent_run, "_get_tracker", lambda: tracker)
    monkeypatch.setattr(agent_run, "_emit", AsyncMock())
    with override_config(settings(USER_MEMORY_ENABLED=enabled)):
        agent_run.run_agent_task("hello")
        if enabled:
            with patch.object(
                background, "drain_learning", side_effect=RuntimeError("x")
            ):
                agent_run.run_agent_task("hello")
    background._tasks.clear()
    # The result does not wait for the reading, and its failure is not the job's.
    assert events == (
        ["completed", "learned", "completed"] if enabled else ["completed"]
    )


async def test_shutdown_waits_for_what_is_being_read(monkeypatch) -> None:
    from baselith.core.api._runtime_services import drain_orchestrator

    waited: list[float] = []

    async def drain(timeout: float) -> None:
        waited.append(timeout)

    monkeypatch.setattr(background, "drain_learning", drain)
    for enabled in (False, True):
        with override_config(settings(USER_MEMORY_ENABLED=enabled)):
            await drain_orchestrator()
    assert waited == [5.0]


async def test_what_one_message_said_the_next_answer_is_given(
    service, model, monkeypatch
) -> None:
    """End to end, on the real orchestrator: sync teaches, both paths recall."""
    from baselith.core.services.user_memory.background import drain_learning
    from baselith.core.services.user_memory.prompt import USER_MEMORY_KEY
    from tests.unit.core.services.user_memory.conftest import fact

    seen: list[str] = []

    class _Sync:
        async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
            seen.append(context.get(USER_MEMORY_KEY, ""))
            return {"response": "hi"}

    class _Stream:
        async def handle(self, query: str, context: dict[str, Any]) -> Any:
            seen.append(context.get(USER_MEMORY_KEY, ""))
            yield "hi"

    orchestrator = Orchestrator(checkpoint_store=InMemoryCheckpointStore())
    orchestrator._flow_handlers["s"] = _Sync()
    orchestrator._stream_handlers["s"] = _Stream()

    async def classify(query: str) -> str:
        return "s"

    monkeypatch.setattr(orchestrator, "classify_intent_async", classify)
    chat = _chat(orchestrator)
    model.answers = [{"facts": [fact("The user is a pilot.", "I am a pilot")]}]
    await chat.handle_chat_async(ChatRequest(query="I am a pilot"))
    await drain_learning(1.0)
    await chat.handle_chat_async(ChatRequest(query="hello there"))
    async for _ in await chat.handle_chat_stream_async(ChatRequest(query="hello you")):
        pass
    await drain_learning(1.0)
    assert seen[0] == ""
    assert all("The user is a pilot." in block for block in seen[1:]) and len(seen) == 3
    # The checkpoint of a run keeps no copy of what the user may delete.
    store = orchestrator.checkpoint_store
    for run_id in list(getattr(store, "_data", {})):
        assert "pilot" not in str((await store.load(run_id)).inputs)
