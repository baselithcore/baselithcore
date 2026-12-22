"""A run's feed catches up on what its client missed, then goes on live.

The Redis run-events bridge keeps a log of each run's progress; both feeds
(``/runs/{id}/events`` and ``/agent/runs/{id}/events``) open with the part that
follows ``Last-Event-ID``.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

import baselith.plugins.api_routers.routes.runs as runs_module
from baselith.core.api.events import EventType
from baselith.core.auth.principal import principal_from_user
from baselith.core.auth.types import AuthRole, AuthUser
from baselith.core.middleware import require_user
from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_RUNNING,
    Checkpoint,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_principal import PRINCIPAL_KEY
from baselith.core.orchestration.run_events import (
    get_run_event_stream,
    publish_run_event,
    reset_run_event_stream,
    set_run_event_broadcaster,
)
from baselith.core.orchestration.run_events_bridge import RedisRunEventsBridge
from baselith.plugins.api_routers.routes.admin import verify_credentials
from tests.unit.core.orchestration._fake_run_redis import FakeRunRedis

pytestmark = [pytest.mark.unit]

ALICE = AuthUser(user_id="alice", tenant_id="t1", roles={AuthRole.USER})
BOB = AuthUser(user_id="bob", tenant_id="t1", roles={AuthRole.USER})


@pytest.fixture
def redis() -> FakeRunRedis:
    return FakeRunRedis()


@pytest.fixture(autouse=True)
async def _bridge(redis):
    reset_run_event_stream()
    bridge = RedisRunEventsBridge(redis, redis, log_ttl_seconds=60)
    await bridge.start()
    yield
    await bridge.stop()
    set_run_event_broadcaster(None)
    reset_run_event_stream()


@pytest.fixture
def store(monkeypatch) -> InMemoryCheckpointStore:
    store = InMemoryCheckpointStore()
    monkeypatch.setattr(runs_module, "get_default_checkpoint_store", lambda: store)
    monkeypatch.setattr(runs_module, "heartbeat_seconds", lambda: 0.05)
    return store


@pytest.fixture
def client(store) -> AsyncClient:
    app = FastAPI()
    app.include_router(runs_module.owner_router)
    app.include_router(runs_module.router)
    app.dependency_overrides[verify_credentials] = lambda: "operator"

    async def as_user(request: Request) -> str:
        request.state.user = BOB if request.headers.get("x-user") == "bob" else ALICE
        return "user"

    app.dependency_overrides[require_user] = as_user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _save(store: Any, status: str, **fields: Any) -> None:
    run = await store.load("r") or Checkpoint(
        run_id="r",
        query="q",
        tenant_id="t1",
        inputs={PRINCIPAL_KEY: principal_from_user(ALICE).to_dict()},
    )
    run.status = status
    for name, value in fields.items():
        setattr(run, name, value)
    await store.save(run)


async def _publish(redis: FakeRunRedis, kind: EventType, **data: Any) -> None:
    """Publish and wait until Redis has it."""
    before = len(redis.published)
    publish_run_event("r", kind, data)
    for _ in range(1000):
        if len(redis.published) > before:
            return
        await asyncio.sleep(0.001)
    raise AssertionError("not published")


async def _step(redis: FakeRunRedis, cursor: int) -> None:
    await _publish(redis, EventType.TOOL_CALL, tool_name="t", cursor=cursor)


async def _attached() -> None:
    for _ in range(500):
        if "r" in get_run_event_stream()._subscribers:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("nobody attached")


async def _feed(client: AsyncClient, last: str | None = None, base="/agent/runs"):
    headers = {"Last-Event-ID": last} if last else {}
    response = await asyncio.wait_for(
        client.get(f"{base}/r/events", headers=headers), 5
    )
    assert response.status_code == 200, response.text
    return [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]


def _brief(events: list[dict[str, Any]]) -> list[Any]:
    return [
        e["data"]["cursor"] if e["type"] == "tool_call" else e["type"] for e in events
    ]


@pytest.mark.parametrize("base", ["/agent/runs", "/runs"])
async def test_a_finished_run_replays_its_progress_then_its_outcome(
    client, store, redis, base
) -> None:
    await _save(store, STATUS_RUNNING)
    await _step(redis, 0)
    await _step(redis, 1)
    await _save(store, STATUS_COMPLETED, answer="done")
    await _publish(redis, EventType.RESPONSE_FINAL, response="done")

    async with client:
        everything = await _feed(client, base=base)
        rest = await _feed(client, everything[0]["id"], base=base)
        nothing_missed = await _feed(client, everything[1]["id"], base=base)

    assert _brief(everything) == [0, 1, "final"]
    assert _brief(rest) == [1, "final"]
    assert _brief(nothing_missed) == ["final"]
    # The answer comes from the checkpoint, under the id the live event had.
    final = everything[-1]
    assert final["data"]["response"] == "done"
    assert final["data"]["replayed_from_checkpoint"] is True
    assert final["id"] == json.loads(redis.published[-1][1])["id"]


async def test_a_running_run_catches_up_and_goes_on_live(client, store, redis) -> None:
    await _save(store, STATUS_RUNNING)
    await _step(redis, 0)
    await _step(redis, 1)
    held = json.loads(redis.published[0][1])["id"]

    async def go_on() -> None:
        await _attached()
        await _step(redis, 2)
        await _publish(redis, EventType.RESPONSE_FINAL, response="live")

    async with client:
        producer = asyncio.ensure_future(go_on())
        events = await _feed(client, held)
        await producer

    assert _brief(events) == [1, 2, "final"]
    assert events[-1]["data"]["response"] == "live"
    assert len({e["id"] for e in events}) == 3


async def test_an_event_in_both_the_log_and_the_live_queue_is_sent_once(
    client, store, redis, monkeypatch
) -> None:
    """Published after the feed subscribed and before it read the log."""
    await _save(store, STATUS_RUNNING)
    real_load, loads = store.load, 0

    async def load(run_id: str) -> Checkpoint | None:
        nonlocal loads
        loads += 1
        if loads == 2:  # subscribed, about to read the log
            await _step(redis, 0)
            await _publish(redis, EventType.RESPONSE_FINAL, response="x")
        return await real_load(run_id)

    monkeypatch.setattr(store, "load", load)
    async with client:
        assert _brief(await _feed(client)) == [0, "final"]


async def test_events_the_live_channel_lost_are_recovered(client, store, redis) -> None:
    """The bridge's subscription is down: nothing arrives, the log has it all."""
    await _save(store, STATUS_RUNNING)

    async def go_on() -> None:
        await _attached()
        redis.deaf = True
        await _step(redis, 0)
        await asyncio.sleep(0.12)  # a quiet interval passes
        await _step(redis, 1)
        redis.deaf = False
        await _step(redis, 2)
        await _publish(redis, EventType.RESPONSE_FINAL, response="x")

    async with client:
        producer = asyncio.ensure_future(go_on())
        events = await _feed(client)
        await producer
    # 1 is recovered before 2 is sent: a client that left holding 2 would
    # otherwise never learn that it missed one.
    assert _brief(events) == [0, 1, 2, "final"]


async def test_a_quiet_feed_looks_in_the_log(client, store, redis) -> None:
    """Nothing live ever arrives, not even the end: only the log and the store."""
    await _save(store, STATUS_RUNNING)

    async def lose_everything() -> None:
        await _attached()
        redis.deaf = True
        await _step(redis, 0)
        await asyncio.sleep(0.12)
        await store.delete("r")

    async with client:
        producer = asyncio.ensure_future(lose_everything())
        assert _brief(await _feed(client)) == [0]
        await producer


async def test_a_burst_costs_one_read_of_the_log(client, store, redis) -> None:
    await _save(store, STATUS_RUNNING)

    async def burst() -> None:
        await _attached()
        for n in range(20):
            publish_run_event("r", EventType.TOOL_CALL, {"cursor": n})
        publish_run_event("r", EventType.RESPONSE_FINAL, {"response": "x"})

    async with client:
        producer = asyncio.ensure_future(burst())
        events = await _feed(client)
        await producer
    assert _brief(events) == [*range(20), "final"]
    assert redis.commands.count("xrange") < 10


async def test_an_event_the_log_refused_is_still_sent(client, store, redis) -> None:
    await _save(store, STATUS_RUNNING)
    redis.refuse["xadd"] = RuntimeError("OOM")

    async def go_on() -> None:
        await _attached()
        await _step(redis, 0)
        await _publish(redis, EventType.RESPONSE_FINAL, response="x")

    async with client:
        producer = asyncio.ensure_future(go_on())
        assert _brief(await _feed(client)) == [0, "final"]
        await producer


async def test_a_client_that_left_at_a_pause_resumes_after_it(
    client, store, redis
) -> None:
    await _save(store, STATUS_RUNNING)
    await _step(redis, 0)
    await _save(store, STATUS_AWAITING_APPROVAL, pending_approval={"tool_name": "pay"})
    await _publish(redis, EventType.HUMAN_REQUEST, tool_name="pay")

    async with client:
        paused = await _feed(client)
        assert _brief(paused) == [0, "human"]
        assert paused[-1]["data"]["tool_name"] == "pay"

        await _step(redis, 1)
        await _save(store, STATUS_COMPLETED, answer="paid", pending_approval=None)
        await _publish(redis, EventType.RESPONSE_FINAL, response="paid")

        assert _brief(await _feed(client, paused[-1]["id"])) == [1, "final"]
        # The old pause is history: it would end the client's loop too early.
        assert _brief(await _feed(client)) == [0, 1, "final"]


async def test_the_reason_of_a_failure_is_not_in_the_log_nor_in_the_feed(
    client, store, redis
) -> None:
    await _save(store, STATUS_RUNNING)
    await _step(redis, 0)
    await _save(store, STATUS_FAILED, error="password=hunter2")
    await _publish(redis, EventType.ERROR, error="password=hunter2")
    async with client:
        events = await _feed(client)
    assert _brief(events) == [0, "error"]
    assert events[-1]["data"]["error"] == "failed"
    assert "hunter2" not in json.dumps(redis.streams)


async def test_a_stranger_gets_no_log(client, store, redis) -> None:
    await _save(store, STATUS_RUNNING)
    await _step(redis, 0)
    redis.commands.clear()
    async with client:
        response = await client.get("/agent/runs/r/events", headers={"x-user": "bob"})
    assert response.status_code == 404
    assert redis.commands == []


async def test_an_unreadable_log_leaves_the_outcome(client, store, redis) -> None:
    await _save(store, STATUS_COMPLETED, answer="done")
    redis.refuse["xrange"] = ConnectionError("down")
    async with client:
        assert _brief(await _feed(client, "whatever")) == ["final"]


@pytest.mark.parametrize(("checkpointed", "ttl"), [(True, 120), (False, 0)])
async def test_the_app_keeps_a_log_only_for_checkpointed_runs(
    monkeypatch, checkpointed, ttl
) -> None:
    from baselith.core.api import _runtime_services
    from baselith.core.orchestration import run_events_bridge

    built: list[int] = []

    class _Bridge:
        def __init__(self, *, log_ttl_seconds: int) -> None:
            built.append(log_ttl_seconds)
            raise RuntimeError("enough")

    monkeypatch.setenv("BASELITH_RUN_EVENTS_BRIDGE", "redis")
    monkeypatch.setenv("BASELITH_RUN_EVENTS_LOG_TTL_SECONDS", "120")
    monkeypatch.setattr(run_events_bridge, "RedisRunEventsBridge", _Bridge)
    monkeypatch.setattr(
        "baselith.core.config.orchestration.get_orchestration_config",
        lambda: SimpleNamespace(checkpoint_enabled=checkpointed),
    )
    await _runtime_services._start_run_events_bridge(SimpleNamespace(state=object()))
    assert built == [ttl]
