"""A failed run is reported as failed by the chat service, and not remembered."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from baselith.core.models.chat import ChatRequest
from baselith.core.orchestration.run_failure import RUN_ERROR_CODE_KEY
from baselith.core.services.chat.service import ChatService, ChatServiceConfig
from baselith.core.services.chat.utils.history import ChatHistoryManager

pytestmark = pytest.mark.unit

FAILED = {"response": "provider down", "error": True, "error_code": "run_failed"}


class _DictCache:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.store.get(key)

    async def set(self, key: str, value: Any) -> None:
        self.store[key] = value


def _service(
    agent: Any, monkeypatch: pytest.MonkeyPatch, **config: Any
) -> tuple[ChatService, _DictCache, list[tuple[str, str]]]:
    cache = _DictCache()
    service = ChatService(
        config=ChatServiceConfig(history_enabled=True, **config),
        history_manager=ChatHistoryManager(cache, max_turns=6),
    )
    service._agent = agent
    metrics: list[tuple[str, str]] = []
    monkeypatch.setattr(
        service,
        "_record_metric",
        lambda name, route="", value=None, failure=None: metrics.append((name, route)),
    )
    return service, cache, metrics


def _streaming_agent(marks: dict[str, Any]) -> Any:
    async def _stream(query: str, context: dict[str, Any], **_: Any) -> Any:
        yield "some text"
        context.update(marks)

    agent = MagicMock(checkpoint_store=None)
    agent.process_stream = _stream
    return agent


async def test_the_response_says_the_run_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = MagicMock()
    agent.process = AsyncMock(return_value=FAILED)
    service, cache, metrics = _service(agent, monkeypatch)

    response = await service.handle_chat_async(
        ChatRequest(query="q", conversation_id="c1")
    )

    assert response.error is True and response.error_code == "run_failed"
    assert response.answer == "provider down"
    assert cache.store == {}
    assert ("chat_request_errors_total", "async_sync") in metrics


async def test_an_answer_says_it_did_not(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = MagicMock()
    agent.process = AsyncMock(return_value={"response": "42"})
    service, cache, metrics = _service(agent, monkeypatch)

    response = await service.handle_chat_async(
        ChatRequest(query="q", conversation_id="c1")
    )

    assert response.error is False and response.error_code is None
    assert cache.store
    assert ("chat_request_errors_total", "async_sync") not in metrics


@pytest.mark.parametrize(
    "marks", [{RUN_ERROR_CODE_KEY: "budget_exceeded"}, {"awaiting_approval": True}]
)
async def test_a_stream_that_did_not_answer_is_not_a_turn(
    marks: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, cache, metrics = _service(_streaming_agent(marks), monkeypatch)

    stream = await service.handle_chat_stream_async(
        ChatRequest(query="q", conversation_id="c1")
    )
    async for _ in stream:
        pass

    assert cache.store == {}, "a notice was stored as what the assistant said"
    code = marks.get(RUN_ERROR_CODE_KEY)
    assert getattr(stream, "error_code", None) == code
    assert (("chat_request_errors_total", "stream") in metrics) is (code is not None)


async def test_a_stream_that_answered_is_a_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, cache, _ = _service(_streaming_agent({}), monkeypatch)
    stream = await service.handle_chat_stream_async(
        ChatRequest(query="q", conversation_id="c1")
    )
    async for _ in stream:
        pass
    assert cache.store and getattr(stream, "error_code", "x") is None


async def test_the_unstreamed_fallback_carries_the_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = MagicMock()
    agent.process = AsyncMock(return_value=FAILED)
    service, _, _ = _service(agent, monkeypatch, streaming_enabled=False)
    stream = await service.handle_chat_stream_async(ChatRequest(query="q"))
    async for _ in stream:
        pass
    assert getattr(stream, "error_code", None) == "run_failed"
