"""``POST /runs/{run_id}/cancel`` — the decision table, the audit trail, the auth.

One checkpoint state, one outcome. A run paused for approval or orphaned is
ended in the store; a run executing here has its task cancelled; one on
another replica is reached over the Redis bridge or refused with 409; a run
that already ended is left alone; an unknown run is 404.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import baselith.plugins.api_routers.routes.runs as runs_module
from baselith.core.api.errors import install_error_handlers
from baselith.core.orchestration import run_events_bridge
from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_RUNNING,
    Checkpoint,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.run_completion import COMPLETION_NOTIFY_KEY
from baselith.core.orchestration.run_control import get_run_control, reset_run_control
from baselith.core.orchestration.run_events import (
    get_run_event_stream,
    reset_run_event_stream,
)
from baselith.plugins.api_routers.routes.admin import verify_credentials

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _fresh_singletons():
    reset_run_control()
    reset_run_event_stream()
    yield
    reset_run_control()
    reset_run_event_stream()


@pytest.fixture
def store() -> InMemoryCheckpointStore:
    return InMemoryCheckpointStore(history_enabled=True)


@pytest.fixture
def audit(monkeypatch) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []

    class _Recorder:
        async def log(self, event_type: Any, **kwargs: Any) -> None:
            records.append({"event_type": event_type, **kwargs})

    monkeypatch.setattr(
        "baselith.core.observability.audit.get_audit_logger", lambda: _Recorder()
    )
    return records


def _app(monkeypatch, store: Any, *, authenticated: bool = True) -> FastAPI:
    monkeypatch.setattr(runs_module, "get_default_checkpoint_store", lambda: store)
    app = FastAPI()
    # The RFC 9457 handlers the real app installs (they promote ``code``).
    install_error_handlers(app)
    app.include_router(runs_module.router)
    if authenticated:
        app.dependency_overrides[verify_credentials] = lambda: "admin"
    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _seed(store: Any, run_id: str, status: str, **fields: Any) -> Checkpoint:
    checkpoint = Checkpoint(run_id=run_id, query="secret query", **fields)
    await store.save(checkpoint)
    checkpoint.status = status
    await store.save(checkpoint)
    return checkpoint


def _live_lease() -> dict[str, Any]:
    return {"owner": "host:1:abc", "lease_expires_at": time.time() + 60}


async def test_unknown_run_is_404(monkeypatch, store, audit) -> None:
    async with _client(_app(monkeypatch, store)) as client:
        response = await client.post("/runs/nope/cancel")
    assert response.status_code == 404
    assert audit[0]["success"] is False and audit[0]["resource"] == "nope"


@pytest.mark.parametrize("status", [STATUS_COMPLETED, STATUS_FAILED])
async def test_finished_run_is_left_alone(monkeypatch, store, audit, status) -> None:
    await _seed(store, "done", status)
    before = await store.load("done")
    async with _client(_app(monkeypatch, store)) as client:
        first = await client.post("/runs/done/cancel")
        second = await client.post("/runs/done/cancel")
    assert first.status_code == second.status_code == 200
    assert first.json() == {
        "run_id": "done",
        "status": "already_finished",
        "delivered": None,
    }
    after = await store.load("done")
    assert after is not None and before is not None
    assert (after.status, after.version, after.error) == (
        before.status,
        before.version,
        before.error,
    )


async def test_paused_run_is_ended_and_its_request_dropped(
    monkeypatch, store, audit
) -> None:
    await _seed(
        store,
        "paused",
        STATUS_AWAITING_APPROVAL,
        pending_approval={"tool_name": "wire_money", "category": "destructive"},
    )
    events = get_run_event_stream().subscribe("paused")
    async with _client(_app(monkeypatch, store)) as client:
        response = await client.post("/runs/paused/cancel", json={"reason": "stale"})
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"

    checkpoint = await store.load("paused")
    assert checkpoint is not None
    assert checkpoint.status == STATUS_FAILED and checkpoint.error == "cancelled"
    # A late reviewer decision finds nothing to land on.
    assert checkpoint.pending_approval is None
    # …and the run's subscribers are told it is over.
    event = events._queue.get_nowait()
    assert event.type.value == "error" and event.data["error"] == "cancelled"
    events.close()


@pytest.mark.parametrize(
    "fields",
    [
        {},  # never leased, or released
        {"owner": "host:1:dead", "lease_expires_at": time.time() - 30},  # expired
    ],
    ids=["unowned", "lease-expired"],
)
async def test_orphan_is_ended_so_the_sweep_never_resumes_it(
    monkeypatch, store, audit, fields
) -> None:
    await _seed(store, "orphan", STATUS_RUNNING, **fields)
    async with _client(_app(monkeypatch, store)) as client:
        response = await client.post("/runs/orphan/cancel")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    checkpoint = await store.load("orphan")
    assert checkpoint is not None
    assert checkpoint.status == STATUS_FAILED and checkpoint.error == "cancelled"
    assert "orphan" not in await store.list_resumable()


async def test_run_executing_here_is_cancelled_through_its_task(
    monkeypatch, store, audit
) -> None:
    await _seed(store, "live", STATUS_RUNNING, **_live_lease())
    started = asyncio.Event()

    class _Manager:
        run_id = "live"
        owner = "host:1:abc"
        checkpoint = Checkpoint(run_id="live")

    async def executor() -> None:
        get_run_control().attach(_Manager())
        started.set()
        await asyncio.Event().wait()

    task = asyncio.ensure_future(executor())
    await started.wait()
    async with _client(_app(monkeypatch, store)) as client:
        first = await client.post("/runs/live/cancel", json={"reason": "stop it"})
        second = await client.post("/runs/live/cancel")
    assert first.status_code == second.status_code == 202
    assert first.json() == {
        "run_id": "live",
        "status": "cancel_requested",
        "delivered": "local",
    }
    # Idempotent: the task was cancelled once, however often the operator asked.
    assert task.cancelling() == 1
    with pytest.raises(asyncio.CancelledError):
        await task
    # Nothing was written to the store: the executing task records its own end.
    checkpoint = await store.load("live")
    assert checkpoint is not None and checkpoint.status == STATUS_RUNNING


class _FakeBridge:
    def __init__(self, delivers: bool = True) -> None:
        self.delivers = delivers
        self.sent: list[tuple[str, str | None]] = []

    async def publish_cancel(self, run_id: str, reason: str | None = None) -> bool:
        self.sent.append((run_id, reason))
        return self.delivers


async def test_run_on_another_replica_is_reached_through_the_bridge(
    monkeypatch, store, audit
) -> None:
    await _seed(store, "remote", STATUS_RUNNING, **_live_lease())
    bridge = _FakeBridge()
    monkeypatch.setattr(run_events_bridge, "_active_bridge", bridge)
    async with _client(_app(monkeypatch, store)) as client:
        response = await client.post("/runs/remote/cancel", json={"reason": "why"})
    assert response.status_code == 202
    assert response.json()["delivered"] == "broadcast"
    assert bridge.sent == [("remote", "why")]


@pytest.mark.parametrize(
    "bridge", [None, _FakeBridge(delivers=False)], ids=["off", "dead"]
)
async def test_run_on_another_replica_without_a_bridge_is_409(
    monkeypatch, store, audit, bridge
) -> None:
    await _seed(store, "remote", STATUS_RUNNING, **_live_lease())
    monkeypatch.setattr(run_events_bridge, "_active_bridge", bridge)
    async with _client(_app(monkeypatch, store)) as client:
        response = await client.post("/runs/remote/cancel")
    assert response.status_code == 409
    assert response.json()["code"] == "run_executing_elsewhere"
    checkpoint = await store.load("remote")
    assert checkpoint is not None and checkpoint.status == STATUS_RUNNING


async def test_a_run_that_ended_while_it_was_asked_about_is_no_error(
    monkeypatch, store, audit
) -> None:
    """Nobody confirms, because the run is over: that is an answer, not a 409."""
    await _seed(store, "remote", STATUS_RUNNING, **_live_lease())

    class _TooLate(_FakeBridge):
        async def publish_cancel(self, run_id: str, reason: str | None = None) -> bool:
            checkpoint = await store.load(run_id)
            checkpoint.status = STATUS_COMPLETED
            await store.save(checkpoint)
            return False

    monkeypatch.setattr(run_events_bridge, "_active_bridge", _TooLate())
    async with _client(_app(monkeypatch, store)) as client:
        response = await client.post("/runs/remote/cancel")
    assert response.status_code == 200
    assert response.json()["status"] == "already_finished"


_JOB = {COMPLETION_NOTIFY_KEY: {"kind": "task_queue.agent_run", "task_id": "job-1"}}


def _queue_holds(monkeypatch, answer: Any) -> None:
    def holds(task_id: str) -> bool:
        assert task_id == "job-1"
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr("baselith.core.task_queue.jobs.agent_run.queue_holds", holds)


@pytest.mark.parametrize(
    ("queue", "status", "error"),
    [
        (True, "cancelled", "cancelled"),
        (ConnectionError("redis down"), "cancelled", "cancelled"),
        (False, "already_finished", "provider 503"),
    ],
    ids=["attempt-to-come", "queue-unreadable", "no-attempt-left"],
)
async def test_a_failed_run_its_queue_will_retry_is_not_finished(
    monkeypatch, store, audit, queue, status, error
) -> None:
    await _seed(store, "job-run", STATUS_FAILED, error="provider 503", inputs=_JOB)
    _queue_holds(monkeypatch, queue)
    async with _client(_app(monkeypatch, store)) as client:
        response = await client.post("/runs/job-run/cancel")
        again = await client.post("/runs/job-run/cancel")
    assert response.status_code == 200
    assert response.json()["status"] == status
    assert again.json()["status"] == "already_finished"
    checkpoint = await store.load("job-run")
    assert checkpoint is not None and checkpoint.error == error


async def test_a_retry_that_owns_the_run_is_asked_though_it_still_reads_failed(
    monkeypatch, store, audit
) -> None:
    await _seed(store, "job-run", STATUS_FAILED, error="503", inputs=_JOB)
    await store.claim("job-run", "host:2:b", 60)
    async with _client(_app(monkeypatch, store)) as client:
        monkeypatch.setattr(run_events_bridge, "_active_bridge", None)
        refused = await client.post("/runs/job-run/cancel")
        monkeypatch.setattr(run_events_bridge, "_active_bridge", _FakeBridge())
        reached = await client.post("/runs/job-run/cancel")
    assert refused.status_code == 409
    assert refused.json()["code"] == "run_executing_elsewhere"
    assert reached.status_code == 202


async def test_a_run_that_keeps_changing_is_409(monkeypatch, store, audit) -> None:
    await _seed(store, "racy", STATUS_AWAITING_APPROVAL)

    class _AlwaysLoses:
        def __getattr__(self, name: str) -> Any:
            return getattr(store, name)

        async def save(self, checkpoint: Checkpoint) -> None:
            raise CheckpointConflictError(checkpoint.run_id, checkpoint.version)

    async with _client(_app(monkeypatch, _AlwaysLoses())) as client:
        response = await client.post("/runs/racy/cancel")
    assert response.status_code == 409
    assert response.json()["code"] == "run_changed"


async def test_a_lost_race_is_retried_against_the_new_state(
    monkeypatch, store, audit
) -> None:
    """The first write loses to a concurrent save; the re-read sees a run that
    has since completed, so the cancel reports that instead of failing it."""
    await _seed(store, "raced", STATUS_AWAITING_APPROVAL)

    class _LosesOnce:
        lost = False

        def __getattr__(self, name: str) -> Any:
            return getattr(store, name)

        async def save(self, checkpoint: Checkpoint) -> None:
            if not self.lost:
                self.lost = True
                other = await store.load(checkpoint.run_id)
                assert other is not None
                other.status = STATUS_COMPLETED
                await store.save(other)
            await store.save(checkpoint)

    async with _client(_app(monkeypatch, _LosesOnce())) as client:
        response = await client.post("/runs/raced/cancel")
    assert response.status_code == 200
    assert response.json()["status"] == "already_finished"


async def test_every_request_is_audited_with_the_principal(
    monkeypatch, store, audit
) -> None:
    await _seed(store, "audited", STATUS_AWAITING_APPROVAL, tenant_id="acme")
    async with _client(_app(monkeypatch, store)) as client:
        await client.post("/runs/audited/cancel", json={"reason": "duplicate"})
        await client.post("/runs/audited/cancel")
    assert len(audit) == 2
    first = audit[0]
    assert first["event_type"].value == "run.cancel"
    assert first["user_id"] == "admin" and first["resource"] == "audited"
    assert first["tenant_id"] == "acme" and first["success"] is True
    assert first["details"]["outcome"] == "cancelled"
    assert first["details"]["reason"] == "duplicate"
    assert first["details"]["previous_status"] == STATUS_AWAITING_APPROVAL
    assert audit[1]["details"]["outcome"] == "already_finished"
    # Never the person's prompt.
    assert "secret query" not in repr(audit)


async def test_a_draining_server_refuses(monkeypatch, store, audit) -> None:
    monkeypatch.setattr("baselith.core.lifecycle.drain.is_draining", lambda: True)
    await _seed(store, "draining", STATUS_AWAITING_APPROVAL)
    async with _client(_app(monkeypatch, store)) as client:
        response = await client.post("/runs/draining/cancel")
    assert response.status_code == 503
    checkpoint = await store.load("draining")
    assert checkpoint is not None and checkpoint.status == STATUS_AWAITING_APPROVAL


async def test_checkpointing_off_is_503(monkeypatch, audit) -> None:
    async with _client(_app(monkeypatch, None)) as client:
        response = await client.post("/runs/x/cancel")
    assert response.status_code == 503


async def test_reason_is_bounded(monkeypatch, store, audit) -> None:
    await _seed(store, "r", STATUS_AWAITING_APPROVAL)
    async with _client(_app(monkeypatch, store)) as client:
        too_long = await client.post("/runs/r/cancel", json={"reason": "x" * 501})
        empty_body = await client.post("/runs/r/cancel")
    assert too_long.status_code == 422
    assert empty_body.status_code == 200  # the body is optional


async def test_cancel_requires_the_admin_credentials(monkeypatch, store, audit) -> None:
    """The negative case: with no credentials nothing is cancelled."""
    await _seed(store, "guarded", STATUS_AWAITING_APPROVAL)
    app = _app(monkeypatch, store, authenticated=False)
    async with _client(app) as client:
        response = await client.post("/runs/guarded/cancel")
    assert response.status_code == 401
    checkpoint = await store.load("guarded")
    assert checkpoint is not None and checkpoint.status == STATUS_AWAITING_APPROVAL
    assert audit == []
