"""``POST /chat`` names the run that answered, so it can be looked up afterwards."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response

import baselith.plugins.api_routers.routes.chat as chat_module
from baselith.core.middleware import require_user
from baselith.core.orchestration.checkpoint import InMemoryCheckpointStore
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.services.chat.service import ChatService

pytestmark = pytest.mark.unit

HEADER = "X-Baselith-Run-Id"


class _Echo:
    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        return {"response": f"you said {query}"}


@pytest.fixture
def store() -> InMemoryCheckpointStore:
    return InMemoryCheckpointStore()


@pytest.fixture
def ask(
    store: InMemoryCheckpointStore, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Any]:
    """POST /chat through the real chat service and orchestrator."""
    from fastapi import FastAPI

    orchestrator = Orchestrator(checkpoint_store=store, default_intent="echo")
    orchestrator._flow_handlers["echo"] = _Echo()

    async def classify(query: str) -> str:
        return "echo"

    monkeypatch.setattr(orchestrator, "classify_intent_async", classify)
    service = ChatService(plugin_registry=None)
    service._agent = orchestrator
    monkeypatch.setattr(chat_module, "chat_service", service)
    app = FastAPI()
    app.include_router(chat_module.router)
    app.dependency_overrides[require_user] = lambda: "user"

    async def post(query: str) -> Response:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://t"
        ) as client:
            return await client.post("/chat", json={"query": query})

    return post


async def test_the_answer_names_its_run(
    ask: Callable[..., Any], store: InMemoryCheckpointStore
) -> None:
    answer = await ask("hello")
    assert answer.status_code == 200, answer.text
    assert answer.json()["answer"] == "you said hello"
    run_id = answer.json()["run_id"]
    assert run_id and answer.headers[HEADER] == run_id
    assert await store.load(run_id) is not None


async def test_an_id_of_another_question_is_not_named(
    ask: Callable[..., Any],
    store: InMemoryCheckpointStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reused key runs the new question under an id of its own."""
    monkeypatch.setattr(chat_module, "chat_run_id", lambda request: "kept")
    assert (await ask("one")).headers[HEADER] == "kept"
    second = await ask("two")
    fresh = second.headers[HEADER]
    assert fresh != "kept" and second.json()["run_id"] == fresh
    kept = await store.load(fresh)
    assert kept is not None and kept.query == "two"
