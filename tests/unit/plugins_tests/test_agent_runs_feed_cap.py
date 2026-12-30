"""``GET /agent/runs/{run_id}/events``: how many feeds one user may hold open.

A feed of a run that never ends stays open for as long as its client does, so
the number per user is bounded, and a slot comes back however the feed ends.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient, Response
from starlette.requests import ClientDisconnect

import baselith.plugins.api_routers.routes._run_http as feed_module
import baselith.plugins.api_routers.routes.runs as runs_module
from baselith.core.api.errors import install_error_handlers
from baselith.core.api.events import AgentEvent, EventType
from baselith.core.auth.principal import principal_from_user
from baselith.core.auth.types import AuthRole, AuthUser
from baselith.core.middleware import require_user
from baselith.core.orchestration.checkpoint import (
    STATUS_COMPLETED,
    STATUS_RUNNING,
    Checkpoint,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_principal import PRINCIPAL_KEY
from baselith.core.orchestration.run_events import RunEventStream
from baselith.plugins.api_routers.routes._run_http import MAX_OWNER_FEEDS
from baselith.plugins.api_routers.routes.admin import verify_credentials

pytestmark = [pytest.mark.unit]

USERS = {
    "alice": AuthUser(user_id="alice", tenant_id="t1", roles={AuthRole.USER}),
    "bob": AuthUser(user_id="bob", tenant_id="t1", roles={AuthRole.USER}),
    "alice-t2": AuthUser(user_id="alice", tenant_id="t2", roles={AuthRole.USER}),
}
ALICE = ("t1", "alice")


@pytest.fixture(autouse=True)
def nobody_attached() -> Iterator[None]:
    feed_module._open_feeds.clear()
    yield
    feed_module._open_feeds.clear()


@pytest.fixture
def store(monkeypatch) -> InMemoryCheckpointStore:
    store = InMemoryCheckpointStore()
    monkeypatch.setattr(runs_module, "get_default_checkpoint_store", lambda: store)
    return store


@pytest.fixture
def stream(monkeypatch) -> RunEventStream:
    stream = RunEventStream()
    monkeypatch.setattr(runs_module, "get_run_event_stream", lambda: stream)
    monkeypatch.setattr(runs_module, "heartbeat_seconds", lambda: 0.05)
    return stream


@pytest.fixture
async def client(store, stream) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(runs_module.owner_router)
    app.include_router(runs_module.router)

    async def as_user(request: Request) -> str:
        request.state.user = USERS[request.headers["x-user"]]
        return "user"

    app.dependency_overrides[require_user] = as_user
    app.dependency_overrides[verify_credentials] = lambda: "operator"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        yield http


async def _seed(store: Any, run_id: str, status: str, owner: str = "alice") -> None:
    user = USERS[owner]
    run = Checkpoint(
        run_id=run_id,
        query="q",
        tenant_id=user.tenant_id,
        inputs={PRINCIPAL_KEY: principal_from_user(user).to_dict()},
    )
    await store.save(run)
    run.status = status
    await store.save(run)


def _open(
    client: AsyncClient, count: int, user: str = "alice", path: str = "/agent/runs/r"
) -> list[asyncio.Task[Response]]:
    """Start ``count`` feeds; each request returns only when its feed ends."""
    get = client.get
    return [
        asyncio.ensure_future(get(f"{path}/events", headers={"x-user": user}))
        for _ in range(count)
    ]


async def _attached(stream: RunEventStream, count: int, run_id: str = "r") -> None:
    for _ in range(500):
        if len(stream._subscribers.get(run_id, ())) == count:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{len(stream._subscribers.get(run_id, ()))} attached")


async def _finish(
    stream: RunEventStream, feeds: list[asyncio.Task[Response]], run_id: str = "r"
) -> list[Response]:
    stream.publish(run_id, AgentEvent(type=EventType.RESPONSE_FINAL))
    return await asyncio.wait_for(asyncio.gather(*feeds), timeout=5)


def _direct_request(user: str = "alice") -> Any:
    """What the route reads of a request, for a feed driven without HTTP."""

    async def is_disconnected() -> bool:
        return False

    return SimpleNamespace(
        state=SimpleNamespace(user=USERS[user]), is_disconnected=is_disconnected
    )


async def test_the_feed_past_the_cap_is_refused_until_one_closes(
    client, store, stream
) -> None:
    await _seed(store, "r", STATUS_RUNNING)
    feeds = _open(client, MAX_OWNER_FEEDS)
    await _attached(stream, MAX_OWNER_FEEDS)

    # Bounded: a feed that was let in would answer only when the run ends.
    refused = await asyncio.wait_for(
        client.get("/agent/runs/r/events", headers={"x-user": "alice"}), timeout=5
    )
    assert refused.status_code == 429
    assert refused.headers["retry-after"] == "5"
    assert refused.headers["content-type"].startswith("application/problem+json")
    assert refused.json()["code"] == "too_many_feeds"
    assert feed_module._open_feeds == {ALICE: MAX_OWNER_FEEDS}

    feeds.pop().cancel()  # one client goes away
    await _attached(stream, MAX_OWNER_FEEDS - 1)
    assert feed_module._open_feeds == {ALICE: MAX_OWNER_FEEDS - 1}
    feeds += _open(client, 1)
    await _attached(stream, MAX_OWNER_FEEDS)

    answers = await _finish(stream, feeds)
    assert [a.status_code for a in answers] == [200] * MAX_OWNER_FEEDS
    assert feed_module._open_feeds == {}


async def test_each_user_has_their_own_slots(client, store, stream) -> None:
    await _seed(store, "r", STATUS_RUNNING)
    await _seed(store, "bobs", STATUS_RUNNING, owner="bob")
    await _seed(store, "other-tenant", STATUS_RUNNING, owner="alice-t2")
    feeds = _open(client, MAX_OWNER_FEEDS)
    await _attached(stream, MAX_OWNER_FEEDS)

    bobs = _open(client, 1, "bob", "/agent/runs/bobs")
    namesake = _open(client, 1, "alice-t2", "/agent/runs/other-tenant")
    await _attached(stream, 1, "bobs")
    await _attached(stream, 1, "other-tenant")
    assert feed_module._open_feeds == {
        ALICE: MAX_OWNER_FEEDS,
        ("t1", "bob"): 1,
        ("t2", "alice"): 1,
    }

    await _finish(stream, feeds)
    (bob,) = await _finish(stream, bobs, "bobs")
    (other,) = await _finish(stream, namesake, "other-tenant")
    assert bob.status_code == other.status_code == 200
    assert feed_module._open_feeds == {}


async def test_at_the_cap_a_run_that_is_not_yours_is_still_unknown(
    client, store, stream
) -> None:
    await _seed(store, "r", STATUS_RUNNING)
    await _seed(store, "bobs", STATUS_RUNNING, owner="bob")
    feeds = _open(client, MAX_OWNER_FEEDS)
    await _attached(stream, MAX_OWNER_FEEDS)

    headers = {"x-user": "alice", "x-request-id": "same"}
    theirs = await client.get("/agent/runs/bobs/events", headers=headers)
    unknown = await client.get("/agent/runs/nope/events", headers=headers)
    assert theirs.status_code == unknown.status_code == 404
    assert "retry-after" not in theirs.headers
    assert (
        theirs.json()["detail"].replace("'bobs'", "'nope'")
        == (unknown.json()["detail"])
    )

    # Nor can a stranger use up the owner's slots by asking for the owner's run.
    stranger = await client.get("/agent/runs/r/events", headers={"x-user": "bob"})
    assert stranger.status_code == 404
    assert feed_module._open_feeds == {ALICE: MAX_OWNER_FEEDS}
    await _finish(stream, feeds)


async def test_the_operators_feed_is_not_counted(client, store, stream) -> None:
    await _seed(store, "r", STATUS_RUNNING)
    feeds = _open(client, MAX_OWNER_FEEDS)
    await _attached(stream, MAX_OWNER_FEEDS)
    feeds += _open(client, MAX_OWNER_FEEDS + 1, path="/runs/r")
    await _attached(stream, 2 * MAX_OWNER_FEEDS + 1)
    assert feed_module._open_feeds == {ALICE: MAX_OWNER_FEEDS}
    answers = await _finish(stream, feeds)
    assert {a.status_code for a in answers} == {200}


async def test_reading_an_ended_run_holds_no_slot(client, store) -> None:
    await _seed(store, "r", STATUS_COMPLETED)
    for _ in range(MAX_OWNER_FEEDS + 2):
        answer = await client.get("/agent/runs/r/events", headers={"x-user": "alice"})
        assert answer.status_code == 200
    assert feed_module._open_feeds == {}


async def test_a_client_that_leaves_mid_stream_gives_its_slot_back(
    store, stream
) -> None:
    await _seed(store, "r", STATUS_RUNNING)
    response = await runs_module.own_run_events("r", _direct_request(), None)
    frames = response.body_iterator
    assert await asyncio.wait_for(anext(frames), timeout=5) == ": keepalive\n\n"
    assert feed_module._open_feeds == {ALICE: 1} and "r" in stream._subscribers

    await frames.aclose()  # type: ignore[attr-defined]

    assert feed_module._open_feeds == {}
    # The frames underneath were closed too, not left to the garbage collector.
    assert "r" not in stream._subscribers


async def test_a_cancelled_feed_gives_its_slot_back(store, stream) -> None:
    await _seed(store, "r", STATUS_RUNNING)
    response = await runs_module.own_run_events("r", _direct_request(), None)

    async def consume() -> None:
        async for _ in response.body_iterator:
            pass

    consumer = asyncio.ensure_future(consume())
    await _attached(stream, 1)
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    assert feed_module._open_feeds == {}


async def test_a_feed_nobody_ever_read_gives_its_slot_back(store, stream) -> None:
    """The client is gone before the first frame: the generator never starts."""
    await _seed(store, "r", STATUS_RUNNING)
    response = await runs_module.own_run_events("r", _direct_request(), None)
    assert feed_module._open_feeds == {ALICE: 1}

    async def gone(_: Any) -> None:
        raise OSError("connection reset")

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    with pytest.raises(ClientDisconnect):
        await response(scope, receive, gone)

    assert feed_module._open_feeds == {}
    assert "r" not in stream._subscribers  # nothing ever ran


async def test_a_feed_that_cannot_be_built_gives_its_slot_back(
    store, stream, monkeypatch
) -> None:
    await _seed(store, "r", STATUS_RUNNING)

    async def broken(_: Any) -> None:
        raise RuntimeError("no snapshot")

    monkeypatch.setattr(feed_module, "snapshot_event", broken)
    for _ in range(MAX_OWNER_FEEDS + 1):
        with pytest.raises(RuntimeError):
            await runs_module.own_run_events("r", _direct_request(), None)
    assert feed_module._open_feeds == {}


def test_a_slot_is_given_back_once() -> None:
    first = feed_module.take_feed_slot("t1", "alice")
    second = feed_module.take_feed_slot("t1", "alice")
    first.release()
    first.release()
    assert feed_module._open_feeds == {ALICE: 1}
    second.release()
    assert feed_module._open_feeds == {}
