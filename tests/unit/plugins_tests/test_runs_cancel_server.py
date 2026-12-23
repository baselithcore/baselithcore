"""An operator cancel through a real ASGI server.

The registry cancels a task, and what that task *is* depends on the server: a
plain route runs in the request task, a ``StreamingResponse`` is driven by the
response task, and a mock cannot say whether cancelling it tears the
connection. This serves the app with uvicorn on a loopback port and drives it
with a real HTTP client, so the proof is the bytes that came back.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

import baselith.plugins.api_routers.routes.runs as runs_module
from baselith.core.orchestration.checkpoint import (
    STATUS_FAILED,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.orchestration.run_control import reset_run_control
from baselith.core.orchestration.run_events import reset_run_event_stream
from baselith.plugins.api_routers.routes.admin import verify_credentials

pytestmark = [pytest.mark.unit]


class _Parked:
    def __init__(self) -> None:
        self.parked = asyncio.Event()

    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        self.parked.set()
        await asyncio.Event().wait()
        return {"response": "never"}


class _ParkedStream:
    def __init__(self) -> None:
        self.parked = asyncio.Event()

    async def handle(self, query: str, context: dict[str, Any]) -> AsyncIterator[str]:
        yield "first "
        self.parked.set()
        await asyncio.Event().wait()
        yield "never"


@contextlib.asynccontextmanager
async def _served(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    # ``log_config=None``: uvicorn's own setup is process-wide, and a level
    # it leaves on ``uvicorn.access`` silences later log tests.
    config = uvicorn.Config(
        app, host="127.0.0.1", port=0, log_config=None, lifespan="off"
    )
    server = uvicorn.Server(config)
    serving = asyncio.ensure_future(server.serve())
    try:
        for _ in range(500):
            if server.started:
                break
            await asyncio.sleep(0.01)
        assert server.started, "uvicorn did not start"
        port = server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=15
        ) as client:
            yield client
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, timeout=10)


def _app(monkeypatch, store: Any, handler: Any, stream_handler: Any) -> FastAPI:
    reset_run_control()
    reset_run_event_stream()
    monkeypatch.setattr(runs_module, "get_default_checkpoint_store", lambda: store)
    orch = Orchestrator(checkpoint_store=store)
    orch._flow_handlers["qa"] = handler
    orch._stream_handlers["s"] = stream_handler

    async def classify(query: str) -> str:
        return "s"

    monkeypatch.setattr(orch, "classify_intent_async", classify)

    app = FastAPI()
    app.include_router(runs_module.router)
    app.dependency_overrides[verify_credentials] = lambda: "admin"

    @app.post("/work/{run_id}")
    async def work(run_id: str) -> dict[str, Any]:
        # Runs in the request task, like ``POST /approvals/{run_id}/resume``.
        result = await orch.process("q", {}, "qa", run_id=run_id)
        return {
            "cancelled": bool(result.get("cancelled")),
            "response": result["response"],
        }

    @app.get("/work-stream/{run_id}")
    async def work_stream(run_id: str) -> StreamingResponse:
        async def body() -> AsyncIterator[str]:
            async with aclosing(orch.process_stream("q", run_id=run_id)) as stream:
                async for chunk in stream:
                    yield chunk

        return StreamingResponse(body(), media_type="text/plain")

    return app


async def test_cancel_through_the_request_that_runs_the_work(monkeypatch) -> None:
    store = InMemoryCheckpointStore()
    handler = _Parked()
    app = _app(monkeypatch, store, handler, _ParkedStream())
    async with _served(app) as client:
        work = asyncio.ensure_future(client.post("/work/run-1"))
        await asyncio.wait_for(handler.parked.wait(), timeout=10)

        cancel = await client.post("/runs/run-1/cancel", json={"reason": "test"})
        assert cancel.status_code == 202
        assert cancel.json() == {
            "run_id": "run-1",
            "status": "cancel_requested",
            "delivered": "local",
        }

        # The request that carried the run answers normally — a torn
        # connection would raise here.
        response = await asyncio.wait_for(work, timeout=10)
        assert response.status_code == 200
        assert response.json() == {"cancelled": True, "response": "Run cancelled."}

        again = await client.post("/runs/run-1/cancel")
        assert again.status_code == 200
        assert again.json()["status"] == "already_finished"
    checkpoint = await store.load("run-1")
    assert checkpoint is not None
    assert checkpoint.status == STATUS_FAILED and checkpoint.error == "cancelled"


async def test_cancel_through_a_streaming_response(monkeypatch) -> None:
    store = InMemoryCheckpointStore()
    stream_handler = _ParkedStream()
    app = _app(monkeypatch, store, _Parked(), stream_handler)
    async with _served(app) as client:
        async with client.stream("GET", "/work-stream/run-2") as response:
            assert response.status_code == 200
            chunks: list[str] = []
            parked = asyncio.ensure_future(stream_handler.parked.wait())

            async def read() -> None:
                async for chunk in response.aiter_text():
                    chunks.append(chunk)

            reader = asyncio.ensure_future(read())
            await asyncio.wait_for(parked, timeout=10)

            cancel = await client.post("/runs/run-2/cancel")
            assert cancel.status_code == 202

            # A clean end of stream (no reset), closing with the notice.
            await asyncio.wait_for(reader, timeout=10)
        assert "".join(chunks).endswith("Run cancelled.")
        assert "never" not in "".join(chunks)
    checkpoint = await store.load("run-2")
    assert checkpoint is not None
    assert checkpoint.status == STATUS_FAILED and checkpoint.error == "cancelled"
