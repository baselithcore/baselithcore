"""Tests for the human-in-the-loop /approvals API."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import baselith.plugins.api_routers.routes.approvals as approvals_module
from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    Checkpoint,
    InMemoryCheckpointStore,
)
from baselith.plugins.api_routers.routes.admin import verify_credentials
from baselith.plugins.api_routers.routes.approvals import router


@pytest.fixture
def store():
    return InMemoryCheckpointStore()


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setattr(approvals_module, "get_default_checkpoint_store", lambda: store)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[verify_credentials] = lambda: "admin"
    return TestClient(app)


async def _paused_run(store, run_id="run-1", tenant=None, intent="test_intent"):
    checkpoint = Checkpoint(
        run_id=run_id, tenant_id=tenant, query="wipe the table", intent=intent
    )
    checkpoint.status = STATUS_AWAITING_APPROVAL
    checkpoint.pending_approval = {"tool": "wipe", "category": "destructive"}
    await store.save(checkpoint)
    return checkpoint


class TestListPending:
    def test_lists_awaiting_runs(self, client, store):
        # TestClient runs the app in its own loop; seed synchronously via run.
        import anyio

        anyio.run(lambda: _paused_run(store))
        resp = client.get("/approvals")
        assert resp.status_code == 200
        body = resp.json()
        assert body["count"] == 1
        entry = body["pending"][0]
        assert entry["run_id"] == "run-1"
        assert entry["pending_approval"]["tool"] == "wipe"

    def test_empty_when_no_paused_runs(self, client):
        resp = client.get("/approvals")
        assert resp.status_code == 200
        assert resp.json() == {
            "pending": [],
            "count": 0,
            "next_cursor": None,
            "has_more": False,
        }

    def test_pages_with_a_cursor(self, client, store):
        import anyio

        async def seed():
            for i in range(5):
                await _paused_run(store, run_id=f"run-{i}")
            running = Checkpoint(run_id="crashed", query="q")  # status running
            await store.save(running)

        anyio.run(seed)
        seen: list[str] = []
        cursor = None
        for _ in range(10):
            params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
            body = client.get("/approvals", params=params).json()
            assert body["count"] <= 2
            seen += [e["run_id"] for e in body["pending"]]
            cursor = body["next_cursor"]
            if not body["has_more"]:
                break
        # Every paused run exactly once; the running checkpoint never listed.
        assert sorted(seen) == [f"run-{i}" for i in range(5)]

    def test_limit_is_capped_and_cursor_validated(self, client):
        assert client.get("/approvals", params={"limit": 201}).status_code == 422
        assert client.get("/approvals", params={"limit": 0}).status_code == 422
        assert client.get("/approvals", params={"cursor": "!!"}).status_code == 400

    def test_running_rows_cost_no_loads(self, client, store, monkeypatch):
        """Only pending runs are listed, and only the page is loaded."""
        import anyio

        async def seed():
            for i in range(50):
                await store.save(Checkpoint(run_id=f"busy-{i}", query="q"))
            for i in range(3):
                await _paused_run(store, run_id=f"run-{i}")

        anyio.run(seed)
        loads = 0
        real_load = store.load

        async def counting_load(run_id):
            nonlocal loads
            loads += 1
            return await real_load(run_id)

        monkeypatch.setattr(store, "load", counting_load)
        body = client.get("/approvals", params={"limit": 2}).json()
        assert len(body["pending"]) == 2
        assert loads == 2
        assert body["has_more"] is True and body["next_cursor"]

    def test_a_decision_between_pages_skips_nothing(self, client, store):
        """Keyset cursor: a run leaving the listing never shifts the next page."""
        import anyio

        async def seed():
            for i in range(4):
                checkpoint = await _paused_run(store, run_id=f"run-{i}")
                checkpoint.updated_at = 1000.0 + i
                await store.save(checkpoint)

        anyio.run(seed)
        first = client.get("/approvals", params={"limit": 2}).json()
        first_ids = [e["run_id"] for e in first["pending"]]

        async def decide_first():
            checkpoint = await store.load(first_ids[0])
            checkpoint.status = "running"  # decided and resumed
            await store.save(checkpoint)

        anyio.run(decide_first)
        second = client.get(
            "/approvals", params={"limit": 2, "cursor": first["next_cursor"]}
        ).json()
        seen = first_ids + [e["run_id"] for e in second["pending"]]
        assert sorted(seen) == [f"run-{i}" for i in range(4)]
        assert second["has_more"] is False

    def test_503_when_checkpointing_disabled(self, monkeypatch):
        monkeypatch.setattr(
            approvals_module, "get_default_checkpoint_store", lambda: None
        )
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[verify_credentials] = lambda: "admin"
        resp = TestClient(app).get("/approvals")
        assert resp.status_code == 503


class TestDecision:
    """Who approved is decided by the authenticated identity, never by the
    request body: an approval attributed to whatever string the client typed
    answers none of the questions an auditor asks afterwards."""

    def test_records_decision_against_the_authenticated_identity(self, client, store):
        import anyio

        anyio.run(lambda: _paused_run(store))
        resp = client.post(
            "/approvals/run-1/decision",
            json={"approved": True, "reason": "ok"},
        )
        assert resp.status_code == 200
        assert resp.json()["recorded"] is True

        loaded = anyio.run(store.load, "run-1")
        decision = loaded.pending_approval["decision"]
        assert decision["approved"] is True
        assert decision["approver"] == "admin"  # the authenticated user
        assert decision["approver_auth_method"] == "http_basic_admin"

    def test_client_supplied_approver_cannot_forge_the_identity(self, client, store):
        import anyio

        anyio.run(lambda: _paused_run(store))
        resp = client.post(
            "/approvals/run-1/decision",
            json={"approved": True, "approver": "someone-else"},
        )
        assert resp.status_code == 200

        loaded = anyio.run(store.load, "run-1")
        decision = loaded.pending_approval["decision"]
        assert decision["approver"] == "admin"
        assert decision["approver_auth_method"] == "http_basic_admin"
        # Kept only as a display label, clearly separated from the identity.
        assert decision["approver_label"] == "someone-else"

    def test_no_label_when_the_body_omits_one(self, client, store):
        import anyio

        anyio.run(lambda: _paused_run(store))
        client.post("/approvals/run-1/decision", json={"approved": False})
        loaded = anyio.run(store.load, "run-1")
        assert loaded.pending_approval["decision"]["approver_label"] is None

    def test_404_for_unknown_run(self, client):
        resp = client.post("/approvals/nope/decision", json={"approved": False})
        assert resp.status_code == 404


class TestResume:
    def test_resume_calls_orchestrator(self, client, store, monkeypatch):
        import anyio

        anyio.run(lambda: _paused_run(store))

        fake_agent = AsyncMock()
        fake_agent.process = AsyncMock(return_value={"response": "done"})

        class _FakeChatService:
            agent = fake_agent

        import baselith.core.chat as chat_module

        monkeypatch.setattr(chat_module, "chat_service", _FakeChatService())
        resp = client.post("/approvals/run-1/resume")
        assert resp.status_code == 200
        assert resp.json()["result"]["response"] == "done"
        fake_agent.process.assert_awaited_once_with(
            "wipe the table", context={}, run_id="run-1", resume=True
        )

    def test_resume_reports_the_outcome_to_the_runs_originator(
        self, client, store, monkeypatch
    ):
        """A queued run paused on approval must reach a terminal task state."""
        import anyio

        anyio.run(lambda: _paused_run(store))
        fake_agent = AsyncMock()
        fake_agent.process = AsyncMock(return_value={"response": "done"})

        class _FakeChatService:
            agent = fake_agent

        import baselith.core.chat as chat_module
        import baselith.core.orchestration.run_completion as run_completion

        notified = AsyncMock(return_value=True)
        monkeypatch.setattr(chat_module, "chat_service", _FakeChatService())
        monkeypatch.setattr(run_completion, "notify_resumed_completion", notified)

        resp = client.post("/approvals/run-1/resume")

        assert resp.status_code == 200
        notified.assert_awaited_once()
        checkpoint, result = notified.await_args.args
        assert checkpoint.run_id == "run-1"
        assert result == {"response": "done"}

    def test_resume_runs_under_the_checkpoint_owner_tenant(
        self, client, store, monkeypatch
    ):
        """The admin's ambient tenant must not leak into another tenant's run."""
        import anyio

        from baselith.core.context import get_current_tenant_id

        anyio.run(lambda: _paused_run(store, tenant="tenant-a"))
        seen: dict[str, object] = {}

        async def _process(query, *, context, run_id, resume):
            seen["ambient"] = get_current_tenant_id()
            seen["context"] = dict(context)
            return {"response": "done"}

        class _FakeChatService:
            agent = AsyncMock()

        _FakeChatService.agent.process = _process
        import baselith.core.chat as chat_module

        monkeypatch.setattr(chat_module, "chat_service", _FakeChatService())
        resp = client.post("/approvals/run-1/resume")
        assert resp.status_code == 200
        assert seen["ambient"] == "tenant-a"
        assert seen["context"] == {"tenant_id": "tenant-a"}

    def test_resume_failure_does_not_echo_internals(self, client, store, monkeypatch):
        import anyio

        anyio.run(lambda: _paused_run(store))
        fake_agent = AsyncMock()
        fake_agent.process = AsyncMock(side_effect=RuntimeError("dsn=postgres://x"))

        class _FakeChatService:
            agent = fake_agent

        import baselith.core.chat as chat_module

        monkeypatch.setattr(chat_module, "chat_service", _FakeChatService())
        resp = client.post("/approvals/run-1/resume")
        assert resp.status_code == 500
        assert "postgres" not in resp.text

    def test_a_run_of_another_feature_is_not_handed_to_the_chat(
        self, client, store, monkeypatch
    ):
        import anyio

        import baselith.core.chat as chat_module

        anyio.run(lambda: _paused_run(store, intent=None))
        chat = MagicMock(agent=AsyncMock())
        monkeypatch.setattr(chat_module, "chat_service", chat)

        resp = client.post("/approvals/run-1/resume")

        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "run_not_orchestrated"
        chat.agent.process.assert_not_awaited()

    def test_resume_404_for_unknown_run(self, client):
        resp = client.post("/approvals/nope/resume")
        assert resp.status_code == 404


class TestResumeDurability:
    """The resume route goes through the orchestrator's restore and lease."""

    @staticmethod
    def _real_orchestrator(store, seen):
        from baselith.core.orchestration.orchestrator import Orchestrator

        class _Peek:
            async def handle(self, query, context):
                seen.update(context)
                return {"response": "resumed"}

        orch = Orchestrator(checkpoint_store=store, default_intent="test_intent")
        orch._flow_handlers["test_intent"] = _Peek()
        return orch

    def test_resume_restores_the_inputs_the_run_started_with(
        self, client, store, monkeypatch
    ):
        import anyio

        async def _seed():
            checkpoint = await _paused_run(store)
            checkpoint.intent = "test_intent"
            checkpoint.inputs = {"strategy": "bfs", "history_text": "user: earlier"}
            await store.save(checkpoint)

        anyio.run(_seed)
        seen: dict = {}

        class _ChatService:
            agent = self._real_orchestrator(store, seen)

        import baselith.core.chat as chat_module

        monkeypatch.setattr(chat_module, "chat_service", _ChatService())
        resp = client.post("/approvals/run-1/resume")

        assert resp.status_code == 200
        assert seen["strategy"] == "bfs"
        assert seen["history_text"] == "user: earlier"

    def test_resume_of_a_run_executing_elsewhere_is_409(
        self, client, store, monkeypatch
    ):
        import anyio

        async def _seed():
            await _paused_run(store)
            await store.claim("run-1", "another-worker", 600.0)

        anyio.run(_seed)
        seen: dict = {}

        class _ChatService:
            agent = self._real_orchestrator(store, seen)

        import baselith.core.chat as chat_module

        monkeypatch.setattr(chat_module, "chat_service", _ChatService())
        resp = client.post("/approvals/run-1/resume")

        assert resp.status_code == 409
        assert seen == {}

    def test_resume_starts_a_fork(self, client, monkeypatch):
        import anyio

        from baselith.core.orchestration.checkpoint_history import fork_run

        store = InMemoryCheckpointStore(history_enabled=True)
        monkeypatch.setattr(
            approvals_module, "get_default_checkpoint_store", lambda: store
        )

        async def _seed():
            await store.save(
                Checkpoint(run_id="run-1", query="q", intent="test_intent")
            )
            await fork_run(store, "run-1", 1, "fork-1")

        anyio.run(_seed)
        seen: dict = {}

        class _ChatService:
            agent = self._real_orchestrator(store, seen)

        import baselith.core.chat as chat_module

        monkeypatch.setattr(chat_module, "chat_service", _ChatService())
        resp = client.post("/approvals/fork-1/resume")

        assert resp.status_code == 200
        assert seen["checkpoint"].run_id == "fork-1"
        assert anyio.run(store.load, "fork-1").status == "completed"
