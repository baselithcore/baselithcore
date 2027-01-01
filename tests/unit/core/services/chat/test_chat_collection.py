"""``kb_label`` opens only the collections an operator exposed."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from baselith.core.config.knowledge import KnowledgeApiConfig
from baselith.core.models.chat import ChatRequest
from baselith.core.services.chat.service import ChatService, ChatServiceConfig
from baselith.core.services.chat.utils.collection import (
    CollectionNotExposedError,
    exposed_collection,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _exposed(monkeypatch: pytest.MonkeyPatch) -> None:
    config = KnowledgeApiConfig(KNOWLEDGE_COLLECTIONS="manuals,faq")
    monkeypatch.setattr(
        "baselith.core.config.knowledge.get_knowledge_config", lambda: config
    )


def _service(seen: list[dict[str, Any]]) -> ChatService:
    async def _process(query: str, context: dict[str, Any], **_: Any) -> dict[str, Any]:
        seen.append(context)
        return {"response": "ok"}

    async def _stream(query: str, context: dict[str, Any], **_: Any) -> Any:
        seen.append(context)
        yield "ok"

    agent = MagicMock(checkpoint_store=None)
    agent.process = AsyncMock(side_effect=_process)
    agent.process_stream = _stream
    service = ChatService(config=ChatServiceConfig(history_enabled=False))
    service._agent = agent
    return service


@pytest.mark.parametrize("label", ["agent_memory", "manuals2", "../manuals"])
async def test_an_unexposed_collection_is_refused_before_any_work(label: str) -> None:
    seen: list[dict[str, Any]] = []
    service = _service(seen)
    request = ChatRequest(query="q", kb_label=label)

    with pytest.raises(CollectionNotExposedError):
        await service.handle_chat_async(request)
    with pytest.raises(CollectionNotExposedError):
        await service.handle_chat_stream_async(request)
    assert seen == []


async def test_an_exposed_collection_is_searched() -> None:
    seen: list[dict[str, Any]] = []
    service = _service(seen)
    request = ChatRequest(query="q", kb_label="manuals")

    await service.handle_chat_async(request)
    async for _ in await service.handle_chat_stream_async(request):
        pass
    assert [context["kb_label"] for context in seen] == ["manuals", "manuals"]


def test_the_default_collection_is_always_available() -> None:
    from baselith.core.config.vectorstore import get_vectorstore_config

    assert exposed_collection(None) is None
    assert exposed_collection("") is None
    assert exposed_collection(get_vectorstore_config().collection_name) is None


def test_the_refusal_is_a_403() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from baselith.core.api.errors import install_error_handlers

    app = FastAPI()
    install_error_handlers(app)

    @app.get("/x")
    async def _route() -> None:
        exposed_collection("agent_memory")

    response = TestClient(app).get("/x")
    assert response.status_code == 403
    assert response.json()["code"] == "insufficient_permissions"
