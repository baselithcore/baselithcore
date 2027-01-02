"""``GET /runs`` and ``GET /runs/{run_id}``: who may ask, about whom, and how."""

from __future__ import annotations

from typing import Any

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import baselith.plugins.api_routers.routes.runs as runs_module
from baselith.core.context import (
    get_current_tenant_id,
    reset_tenant_context,
    set_tenant_context,
)
from baselith.core.orchestration.checkpoint import Checkpoint, InMemoryCheckpointStore
from baselith.plugins.api_routers.routes.admin import verify_credentials

pytestmark = pytest.mark.unit


class _Store(InMemoryCheckpointStore):
    """Remembers which tenant was bound when it was read."""

    def __init__(self) -> None:
        super().__init__(history_enabled=True)
        self.read_as: list[str | None] = []

    async def load(self, run_id: str) -> Checkpoint | None:
        self.read_as.append(get_current_tenant_id())
        return await super().load(run_id)

    async def list_runs(self, **filters: Any) -> list[dict[str, Any]]:
        self.read_as.append(get_current_tenant_id())
        return await super().list_runs(**filters)


@pytest.fixture
def store() -> _Store:
    store = _Store()

    async def seed() -> None:
        await store.save(
            Checkpoint(run_id="ours", tenant_id="acme", query="SECRET", status="failed")
        )
        await store.save(Checkpoint(run_id="theirs", tenant_id="rival"))

    anyio.run(seed)
    return store


@pytest.fixture
def app(store: _Store, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    monkeypatch.setattr(runs_module, "get_default_checkpoint_store", lambda: store)
    app = FastAPI()
    app.include_router(runs_module.router)
    return app


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    app.dependency_overrides[verify_credentials] = lambda: "admin"
    return TestClient(app)


@pytest.mark.parametrize("path", ["/runs", "/runs/ours"])
def test_only_an_administrator_may_ask(app: FastAPI, path: str) -> None:
    assert TestClient(app).get(path).status_code == 401


def test_another_tenants_run_answers_like_an_unknown_one(client: TestClient) -> None:
    other = client.get("/runs/theirs", params={"tenant_id": "acme"})
    unknown = client.get("/runs/nope", params={"tenant_id": "acme"})
    assert other.status_code == unknown.status_code == 404
    assert other.text.replace("theirs", "nope") == unknown.text


@pytest.mark.parametrize("path", ["/runs", "/runs/ours"])
def test_the_store_is_read_as_the_tenant_asked_about(
    client: TestClient, store: _Store, path: str
) -> None:
    """Under row-level security the database answers for the bound tenant only."""
    assert client.get(path, params={"tenant_id": "acme"}).status_code == 200
    assert store.read_as == ["acme"]


def test_without_a_tenant_it_is_the_requests_own(
    client: TestClient, store: _Store
) -> None:
    assert client.get("/runs/ours").status_code == 404
    token = set_tenant_context("acme")
    try:
        assert client.get("/runs/ours").status_code == 200
        listed = client.get("/runs").json()["runs"]
    finally:
        reset_tenant_context(token)
    assert [run["run_id"] for run in listed] == ["ours"]


@pytest.mark.parametrize("path", ["/runs", "/runs/ours"])
def test_the_frameworks_own_tenant_is_refused(client: TestClient, path: str) -> None:
    assert client.get(path, params={"tenant_id": "system"}).status_code == 400


def test_bad_queries_are_refused(client: TestClient) -> None:
    assert client.get("/runs", params={"cursor": "!!"}).status_code == 400
    assert client.get("/runs", params={"status": "odd"}).status_code == 422
    assert client.get("/runs", params={"limit": 500}).status_code == 422


def test_the_listing_filters_by_state_and_shows_no_question(client: TestClient) -> None:
    acme = {"tenant_id": "acme"}
    failed = client.get("/runs", params={**acme, "status": "failed"})
    assert [run["error_code"] for run in failed.json()["runs"]] == ["run_failed"]
    assert "SECRET" not in failed.text
    running = client.get("/runs", params={**acme, "status": "running"}).json()
    assert running["runs"] == [] and running["has_more"] is False


def test_checkpointing_off_says_so(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runs_module, "get_default_checkpoint_store", lambda: None)
    assert client.get("/runs").status_code == 503


def test_a_fork_is_audited_with_who_made_it(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    class _Logger:
        async def log(self, event_type: Any, **fields: Any) -> None:
            events.append((event_type.value, fields))

    monkeypatch.setattr(
        "baselith.core.observability.audit.get_audit_logger", lambda: _Logger()
    )
    made = client.post("/runs/ours/fork", json={"version": 1, "new_run_id": "copy"})
    assert made.status_code == 200
    ((kind, fields),) = events
    assert (kind, fields["user_id"], fields["resource"]) == (
        "run.fork",
        "admin",
        "copy",
    )
    assert fields["details"]["source_run_id"] == "ours"
    assert fields["details"]["source_version"] == 1
    assert fields["tenant_id"] == "acme"
