"""A chat answer, stopped and followed by the user who asked for it.

Served by uvicorn on a loopback port: one connection streams the answer, a
second one follows the same run and a third stops it, so what is proven is the
bytes each of them received.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request

import baselith.plugins.api_routers.routes.chat as chat_module
import baselith.plugins.api_routers.routes.runs as runs_module
from baselith.core.auth.types import AuthRole, AuthUser
from baselith.core.middleware import require_user
from baselith.core.middleware._identity_binding import bind_user_identity
from baselith.core.models.chat import ChatRequest
from baselith.core.orchestration.checkpoint import InMemoryCheckpointStore
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.orchestration.run_control import reset_run_control
from baselith.core.orchestration.run_events import reset_run_event_stream
from baselith.core.services.chat.stream_session import open_chat_stream

pytestmark = [pytest.mark.unit]

RUN_ID = "x-baselith-run-id"


class _Answer:
    """Streams one chunk, then waits to be released (or cancelled)."""

    def __init__(self) -> None:
        self.parked = asyncio.Event()
        self.release = asyncio.Event()

    async def handle(self, query: str, context: dict[str, Any]) -> AsyncIterator[str]:
        yield "first "
        self.parked.set()
        await self.release.wait()
        yield "last"


@pytest.fixture
def answer() -> _Answer:
    return _Answer()


@pytest.fixture
async def client(monkeypatch, answer) -> AsyncIterator[httpx.AsyncClient]:
    reset_run_control()
    reset_run_event_stream()
    store = InMemoryCheckpointStore()
    monkeypatch.setattr(runs_module, "get_default_checkpoint_store", lambda: store)
    orchestrator = Orchestrator(checkpoint_store=store)
    orchestrator._stream_handlers["s"] = answer

    async def classify(query: str) -> str:
        return "s"

    monkeypatch.setattr(orchestrator, "classify_intent_async", classify)
    service = SimpleNamespace(
        agent=orchestrator,
        config=SimpleNamespace(streaming_enabled=True),
        history_manager=None,
        _history_key=lambda req: None,
        _record_metric=lambda *a, **k: None,
    )

    async def handle(req: ChatRequest, *, run_id: str | None = None) -> Any:
        return await open_chat_stream(service, req, run_id)  # type: ignore[arg-type]

    monkeypatch.setattr(
        chat_module, "chat_service", SimpleNamespace(handle_chat_stream_async=handle)
    )

    async def as_user(request: Request) -> str:
        name = request.headers["x-user"]
        request.state.user = AuthUser(user_id=name, roles={AuthRole.USER})
        bind_user_identity(request.state.user)
        return "user"

    app = FastAPI()
    app.include_router(chat_module.router)
    app.include_router(runs_module.owner_router)
    app.dependency_overrides[require_user] = as_user

    # ``log_config=None``: uvicorn's own setup is process-wide, and a level
    # it leaves on ``uvicorn.access`` silences later log tests.
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None, lifespan="off")
    )
    serving = asyncio.ensure_future(server.serve())
    for _ in range(500):
        if server.started:
            break
        await asyncio.sleep(0.01)
    assert server.started, "uvicorn did not start"
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=15
        ) as http:
            yield http
    finally:
        answer.release.set()
        server.should_exit = True
        await asyncio.wait_for(serving, timeout=10)
        reset_run_control()
        reset_run_event_stream()


class _Feed:
    """One SSE response read in the background."""

    def __init__(self) -> None:
        self.text = ""
        self.headers: httpx.Headers = httpx.Headers()
        self.opened = asyncio.Event()

    async def read(self, client: httpx.AsyncClient, *args: Any, **kw: Any) -> str:
        async with client.stream(*args, **kw) as response:
            assert response.status_code == 200
            self.headers = response.headers
            self.opened.set()
            async for chunk in response.aiter_text():
                self.text += chunk
        return self.text


@contextlib.asynccontextmanager
async def _asked(
    client: httpx.AsyncClient, answer: _Answer, **headers: str
) -> AsyncIterator[tuple[asyncio.Task[str], str]]:
    """Alice's question, once it is being answered: the task and the run id."""
    feed = _Feed()
    task = asyncio.create_task(
        feed.read(
            client,
            "POST",
            "/chat/stream",
            json={"query": "q"},
            headers={"x-user": "alice", **headers},
        )
    )
    await asyncio.wait_for(feed.opened.wait(), timeout=10)
    await asyncio.wait_for(answer.parked.wait(), timeout=10)
    try:
        yield task, feed.headers[RUN_ID]
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _follow(client: httpx.AsyncClient, run_id: str) -> asyncio.Task[str]:
    """Attach to the run and wait until the feed is subscribed."""
    from baselith.core.orchestration.run_events import get_run_event_stream

    task = asyncio.create_task(
        _Feed().read(
            client, "GET", f"/agent/runs/{run_id}/events", headers={"x-user": "alice"}
        )
    )
    for _ in range(500):
        if run_id in get_run_event_stream()._subscribers:
            return task
        await asyncio.sleep(0.01)
    raise AssertionError("the feed never subscribed")


async def test_the_user_stops_their_answer_and_both_connections_end(
    client, answer
) -> None:
    async with _asked(client, answer) as (answering, run_id):
        following = await _follow(client, run_id)
        path = f"/agent/runs/{run_id}/cancel"
        refused = await client.post(path, headers={"x-user": "bob"})
        assert refused.status_code == 404
        assert not answering.done()

        stopped = await client.post(path, headers={"x-user": "alice"})
        assert stopped.status_code == 202
        assert stopped.json()["status"] == "cancel_requested"

        text = await asyncio.wait_for(answering, timeout=10)
        assert "Run cancelled." in text and "last" not in text
        assert '"error":"cancelled"' in await asyncio.wait_for(following, timeout=10)


async def test_a_second_connection_is_handed_the_streamed_answer(
    client, answer
) -> None:
    async with _asked(client, answer) as (answering, run_id):
        following = await _follow(client, run_id)
        answer.release.set()
        await asyncio.wait_for(answering, timeout=10)
        feed = await asyncio.wait_for(following, timeout=10)
        assert "event: final" in feed and "first last" in feed

        late = await client.get(
            f"/agent/runs/{run_id}/events", headers={"x-user": "alice"}
        )
        assert "first last" in late.text and "replayed_from_checkpoint" in late.text


async def test_a_retry_of_a_running_request_names_its_run(client, answer) -> None:
    key = {"Idempotency-Key": "k-1"}
    async with _asked(client, answer, **key) as (_, run_id):
        retry = await client.post(
            "/chat/stream", json={"query": "q"}, headers={"x-user": "alice", **key}
        )
        assert retry.status_code == 409
        assert retry.headers[RUN_ID] == run_id


async def test_no_header_names_a_run_nobody_can_address(
    client, answer, monkeypatch
) -> None:
    monkeypatch.setattr(
        "baselith.core.config.orchestration.get_orchestration_config",
        lambda: SimpleNamespace(checkpoint_enabled=False),
    )
    with pytest.raises(KeyError):
        async with _asked(client, answer):
            pass
