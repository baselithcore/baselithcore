"""``GET /agent/status/{task_id}`` answers whoever queued the run, and nobody else.

The record holds the answer, so the rule is the one of ``/agent/runs/{run_id}``.
The run is queued through the route and read back from a real ``TaskTracker``: only
Redis and the queue are stand-ins.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

import baselith.plugins.api_routers.routes.async_runs as async_runs
from baselith.core.config.task_queue import TaskQueueConfig
from baselith.core.context import reset_tenant_context, set_tenant_context
from baselith.core.middleware import require_user
from baselith.core.middleware._identity_binding import bind_user_identity
from baselith.core.task_queue.status import TaskStatus, TaskTracker
from tests.unit.core.task_queue.test_admission import _Redis
from tests.unit.plugins_tests.test_agent_runs_router import USERS

pytestmark = [pytest.mark.unit]

#: The same person through another credential, and the person's own delegate.
ALICES = ["alice", "reader"]
STRANGERS = ["bob", "root", "alice-t2", "alices-bot"]


class _HashRedis(_Redis):
    def hgetall(self, key: str) -> dict[str, bytes]:
        return self.hashes.get(key, {})


@pytest.fixture
def tracker() -> Iterator[TaskTracker]:
    tracker = TaskTracker(_HashRedis())  # type: ignore[arg-type]
    queue = MagicMock()
    queue.enqueue.return_value = SimpleNamespace(id="job-1")
    config = TaskQueueConfig(redis_url="redis://localhost:6379/0")
    scheduler = "baselith.core.task_queue.scheduler"
    with (
        patch(f"{scheduler}.get_queue", return_value=queue),
        patch(f"{scheduler}.get_task_tracker", return_value=tracker),
        patch("baselith.core.config.get_task_queue_config", return_value=config),
        patch.object(async_runs, "_tracker", return_value=tracker),
    ):
        yield tracker


@pytest.fixture
async def client() -> Any:
    app = FastAPI()
    app.include_router(async_runs.router)

    async def as_user(request: Request) -> Any:
        """What ``require_user`` binds, and its role; anonymous when auth is off."""
        user = USERS.get(request.headers.get("x-user", ""))
        tenant = set_tenant_context(user.tenant_id if user else "default")
        if user is not None:
            request.state.user = user
            bind_user_identity(user)
        yield "user" if user else "anonymous"
        reset_tenant_context(tenant)

    app.dependency_overrides[require_user] = as_user
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def _read(client: AsyncClient, who: str) -> Any:
    return await client.get("/agent/status/job-1", headers={"x-user": who})


async def _queue_a_run(client: AsyncClient, tracker: TaskTracker, who: str) -> None:
    sent = await client.post(
        "/agent/async", json={"query": "private"}, headers={"x-user": who}
    )
    assert sent.status_code == 202
    tracker.mark_completed("job-1", result={"answer": "a private answer"})


@pytest.mark.parametrize("who", ALICES)
async def test_who_queued_the_run_reads_it(
    client: AsyncClient, tracker: TaskTracker, who: str
) -> None:
    await _queue_a_run(client, tracker, "alice")

    got = await _read(client, who)

    assert got.status_code == 200
    assert got.json()["result"] == {"answer": "a private answer"}
    assert "principal" not in got.json()


@pytest.mark.parametrize("who", [*STRANGERS, ""])
async def test_anyone_else_gets_the_404_of_an_unknown_id(
    client: AsyncClient, tracker: TaskTracker, who: str
) -> None:
    await _queue_a_run(client, tracker, "alice")

    got = await _read(client, who)
    unknown = await client.get("/agent/status/nope", headers={"x-user": who})

    assert got.status_code == unknown.status_code == 404
    assert got.json() == unknown.json()


async def test_an_agent_reads_what_it_queued_and_so_does_its_user(
    client: AsyncClient, tracker: TaskTracker
) -> None:
    await _queue_a_run(client, tracker, "alices-bot")

    codes = {
        who: (await _read(client, who)).status_code
        for who in ("alices-bot", "alice", "bob")
    }

    assert codes == {"alices-bot": 200, "alice": 200, "bob": 404}


@pytest.mark.parametrize("who", [*ALICES, *STRANGERS])
async def test_a_run_queued_before_owners_were_recorded_is_nobodys(
    client: AsyncClient, tracker: TaskTracker, who: str
) -> None:
    tracker.set_status("job-1", TaskStatus.COMPLETED, tenant_id="t1")

    assert (await _read(client, who)).status_code == 404


async def test_polling_works_where_nobody_authenticates(
    client: AsyncClient, tracker: TaskTracker
) -> None:
    await _queue_a_run(client, tracker, "")

    assert (await _read(client, "")).status_code == 200
    assert (await _read(client, "bob")).status_code == 404


def test_a_record_of_an_owner_that_cannot_be_read_is_nobodys(
    tracker: TaskTracker,
) -> None:
    tracker.set_status("job-1", TaskStatus.COMPLETED, tenant_id="t1")
    key = f"{tracker.PREFIX}job-1"
    tracker._conn.hset(key, mapping={"principal": "{broken"})

    assert tracker.get_status_for_caller("job-1", "t1", None) is None
    assert "principal" not in (tracker.get_status("job-1") or {})
