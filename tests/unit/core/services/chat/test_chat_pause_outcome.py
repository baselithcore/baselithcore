"""A run paused for human approval is an outcome of its own at the chat edge.

Regression: the orchestrator answered a durable pause with ``awaiting_approval``
and the ``run_id``, but ``ChatService`` kept only the answer text, so ``/chat``
returned the pause notice as if it were the assistant's answer (the run id only
inside that sentence), and the notice was recorded as an assistant turn.
"""

import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

sys.modules.setdefault("sentence_transformers", MagicMock())
sys.modules.setdefault("torch", MagicMock())

import pytest  # noqa: E402

from baselith.core.models.chat import ChatRequest, ChatResponse  # noqa: E402
from baselith.core.services.chat.service import (  # noqa: E402
    ChatService,
    ChatServiceConfig,
)
from baselith.core.services.chat.utils.conversation import is_recordable  # noqa: E402
from baselith.core.services.chat.utils.history import ChatHistoryManager  # noqa: E402

pytestmark = [pytest.mark.unit]

PAUSED: dict[str, Any] = {
    "response": "run 'r-1' paused awaiting approval — record a decision and resume",
    "intent": "ops",
    "error": False,
    "awaiting_approval": True,
    "run_id": "r-1",
    "pending_approval": {"tool_name": "wipe", "category": "destructive"},
}


class _DictCache:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.store.get(key)

    async def set(self, key: str, value: Any) -> None:
        self.store[key] = value


def _service(cache: _DictCache) -> ChatService:
    return ChatService(
        config=ChatServiceConfig(history_enabled=True),
        plugin_registry=MagicMock(),
        history_manager=ChatHistoryManager(cache, max_turns=6),
    )


def _agent(result: dict[str, Any]) -> MagicMock:
    agent = MagicMock()
    agent.process = AsyncMock(return_value=result)
    return agent


async def test_a_paused_run_is_reported_as_paused_and_not_recorded() -> None:
    cache = _DictCache()
    service = _service(cache)

    with patch.object(ChatService, "agent", new=_agent(PAUSED)):
        response = await service.handle_chat_async(
            ChatRequest(query="wipe the staging db", conversation_id="c1")
        )

    assert response.awaiting_approval is True
    assert response.run_id == "r-1"
    assert response.pending_approval == {"tool_name": "wipe", "category": "destructive"}
    assert response.answer == PAUSED["response"]
    assert cache.store == {}, "a pause notice is not an assistant turn"


async def test_an_answer_carries_no_pause_fields_and_is_recorded() -> None:
    cache = _DictCache()
    service = _service(cache)

    with patch.object(ChatService, "agent", new=_agent({"response": "Paris."})):
        response = await service.handle_chat_async(
            ChatRequest(query="Capital of France?", conversation_id="c1")
        )

    assert response.awaiting_approval is False
    assert response.run_id is None and response.pending_approval is None
    assert cache.store, "a real answer is still recorded"


def test_the_sync_path_reports_the_pause_too() -> None:
    service = _service(_DictCache())
    with patch.object(ChatService, "agent", new=_agent(PAUSED)):
        response = service.handle_chat(ChatRequest(query="wipe"))
    assert response.awaiting_approval is True and response.run_id == "r-1"


def test_is_recordable_refuses_a_pause() -> None:
    assert not is_recordable(PAUSED)
    assert is_recordable({"response": "Paris."})
    assert not is_recordable({"response": "boom", "error": True})


def test_the_fields_are_additive_and_default_off() -> None:
    response = ChatResponse(answer="hi")
    dumped = response.model_dump()
    assert dumped["awaiting_approval"] is False
    assert dumped["run_id"] is None and dumped["pending_approval"] is None
