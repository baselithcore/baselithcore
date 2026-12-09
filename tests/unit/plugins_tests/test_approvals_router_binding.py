"""``POST /approvals/{run_id}/decision`` answers the request the reviewer saw.

The route used to call ``record_approval_decision`` with no binding at all, so
a decision landed on whatever the run held pending when it arrived: a reviewer
approves call A, the run resumes and pauses at call B, and a retried POST (or a
second reviewer on a stale listing) approves B unseen; a denial could be
replaced by a later approval before the resume. The body now takes the
``tool_name`` and ``args_digest`` the listing returned; they are checked against
the pending request, a second decision on one request is refused, and a client
that sends neither still works but is told its decision was not bound.
"""

from __future__ import annotations

import logging
from typing import Any

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import baselith.plugins.api_routers.routes.approvals as approvals_module
from baselith.core.api.errors import install_error_handlers
from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    Checkpoint,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_approval_match import new_pending_request
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.plugins.api_routers.routes.admin import verify_credentials
from baselith.plugins.api_routers.routes.approvals import router

pytestmark = pytest.mark.unit

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64


@pytest.fixture
def store() -> InMemoryCheckpointStore:
    return InMemoryCheckpointStore()


@pytest.fixture
def client(store: InMemoryCheckpointStore, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(approvals_module, "get_default_checkpoint_store", lambda: store)
    app = FastAPI()
    install_error_handlers(app)  # the problem+json documents clients read
    app.include_router(router)
    app.dependency_overrides[verify_credentials] = lambda: "admin"
    return TestClient(app)


def _pause(
    store: InMemoryCheckpointStore,
    *,
    tool: str = "send_payment",
    digest: str | None = DIGEST_A,
    run_id: str = "run-1",
    previous: dict[str, Any] | None = None,
    occurrence: int = 0,
) -> None:
    async def go() -> None:
        loaded = await store.load(run_id)
        checkpoint = loaded or Checkpoint(run_id=run_id, query="pay")
        checkpoint.status = STATUS_AWAITING_APPROVAL
        checkpoint.pending_approval = new_pending_request(
            tool,
            "destructive",
            digest,
            previous if previous is not None else checkpoint.pending_approval,
            occurrence=occurrence,
            preview='{"to":"bob"}',
        )
        await store.save(checkpoint)

    anyio.run(go)


def _pending(store: InMemoryCheckpointStore, run_id: str = "run-1") -> dict[str, Any]:
    async def go() -> dict[str, Any]:
        checkpoint = await store.load(run_id)
        assert checkpoint is not None and checkpoint.pending_approval is not None
        return dict(checkpoint.pending_approval)

    return anyio.run(go)


class TestABoundDecision:
    def test_the_values_the_listing_returns_are_what_the_reviewer_echoes(
        self, client: TestClient, store: InMemoryCheckpointStore
    ) -> None:
        _pause(store)
        (entry,) = client.get("/approvals").json()["pending"]
        seen = entry["pending_approval"]

        resp = client.post(
            "/approvals/run-1/decision",
            json={
                "approved": True,
                "tool_name": seen["tool_name"],
                "args_digest": seen["args_digest"],
            },
        )

        assert resp.status_code == 200
        assert resp.json() == {
            "run_id": "run-1",
            "recorded": True,
            "approved": True,
            "bound": True,
        }
        assert _pending(store)["decision"]["approved"] is True

    def test_a_decision_for_the_call_that_is_no_longer_pending_is_refused(
        self, client: TestClient, store: InMemoryCheckpointStore
    ) -> None:
        """Reviewer approved A, the run moved on to B, a retried POST arrives."""
        _pause(store, digest=DIGEST_A)
        first = client.post(
            "/approvals/run-1/decision",
            json={
                "approved": True,
                "tool_name": "send_payment",
                "args_digest": DIGEST_A,
            },
        )
        assert first.status_code == 200
        _pause(store, digest=DIGEST_B)  # the resumed run pauses at call B

        retry = client.post(
            "/approvals/run-1/decision",
            json={
                "approved": True,
                "tool_name": "send_payment",
                "args_digest": DIGEST_A,
            },
        )

        assert retry.status_code == 409
        assert retry.json()["code"] == "approval_mismatch"
        assert "decision" not in _pending(store)  # B was not approved unseen

    def test_another_tool_is_refused(
        self, client: TestClient, store: InMemoryCheckpointStore
    ) -> None:
        _pause(store, tool="delete_all")
        resp = client.post(
            "/approvals/run-1/decision",
            json={"approved": True, "tool_name": "send_payment"},
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "approval_mismatch"
        assert "decision" not in _pending(store)

    def test_a_digest_the_request_does_not_carry_is_refused(
        self, client: TestClient, store: InMemoryCheckpointStore
    ) -> None:
        """A request bound by name only has no digest: it matches none."""
        _pause(store, digest=None)
        resp = client.post(
            "/approvals/run-1/decision",
            json={"approved": True, "args_digest": DIGEST_A},
        )
        assert resp.status_code == 409
        assert "decision" not in _pending(store)

    def test_a_name_only_request_can_still_be_bound_by_its_tool(
        self, client: TestClient, store: InMemoryCheckpointStore
    ) -> None:
        _pause(store, digest=None)
        resp = client.post(
            "/approvals/run-1/decision",
            json={"approved": False, "tool_name": "send_payment"},
        )
        assert resp.status_code == 200 and resp.json()["bound"] is True

    def test_the_mismatch_text_does_not_echo_the_pending_request(
        self, client: TestClient, store: InMemoryCheckpointStore
    ) -> None:
        _pause(store, tool="delete_all", digest=DIGEST_B)
        resp = client.post(
            "/approvals/run-1/decision",
            json={
                "approved": True,
                "tool_name": "send_payment",
                "args_digest": DIGEST_A,
            },
        )
        assert "delete_all" not in resp.text and DIGEST_B not in resp.text


class TestOneDecisionPerRequest:
    def test_a_denial_cannot_be_overwritten_by_an_approval(
        self, client: TestClient, store: InMemoryCheckpointStore
    ) -> None:
        _pause(store)
        denied = client.post("/approvals/run-1/decision", json={"approved": False})
        assert denied.status_code == 200

        later = client.post("/approvals/run-1/decision", json={"approved": True})

        assert later.status_code == 409
        assert later.json()["code"] == "approval_already_decided"
        assert _pending(store)["decision"]["approved"] is False

    def test_a_second_bound_decision_on_one_request_is_refused(
        self, client: TestClient, store: InMemoryCheckpointStore
    ) -> None:
        _pause(store)
        body = {"approved": True, "tool_name": "send_payment", "args_digest": DIGEST_A}
        assert client.post("/approvals/run-1/decision", json=body).status_code == 200
        again = client.post("/approvals/run-1/decision", json=body)
        assert again.status_code == 409
        assert again.json()["code"] == "approval_already_decided"

    def test_a_run_with_nothing_pending_is_still_404(
        self, client: TestClient, store: InMemoryCheckpointStore
    ) -> None:
        anyio.run(store.save, Checkpoint(run_id="idle", query="q"))
        assert (
            client.post("/approvals/idle/decision", json={"approved": True}).status_code
            == 404
        )
        assert (
            client.post("/approvals/nope/decision", json={"approved": True}).status_code
            == 404
        )

    def test_a_store_that_keeps_moving_is_a_conflict_not_a_500(
        self,
        client: TestClient,
        store: InMemoryCheckpointStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _pause(store)

        async def moving(*_a: Any, **_k: Any) -> bool:
            raise CheckpointConflictError("run-1", 3)

        monkeypatch.setattr(approvals_module, "record_approval_decision", moving)
        resp = client.post("/approvals/run-1/decision", json={"approved": True})
        assert resp.status_code == 409


class TestAnUnboundDecision:
    """An older client sends neither field: it keeps working, and is told."""

    def test_it_is_recorded_and_the_response_says_it_was_not_bound(
        self, client: TestClient, store: InMemoryCheckpointStore
    ) -> None:
        _pause(store)
        resp = client.post("/approvals/run-1/decision", json={"approved": True})
        assert resp.status_code == 200
        assert resp.json() == {
            "run_id": "run-1",
            "recorded": True,
            "approved": True,
            "bound": False,
        }

    def test_the_deprecation_is_logged_for_the_operator(
        self,
        client: TestClient,
        store: InMemoryCheckpointStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _pause(store)
        with caplog.at_level(logging.WARNING):
            client.post("/approvals/run-1/decision", json={"approved": True})
        assert any("unbound" in r.getMessage() for r in caplog.records)

    def test_a_bound_decision_does_not_warn(
        self,
        client: TestClient,
        store: InMemoryCheckpointStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _pause(store)
        with caplog.at_level(logging.WARNING):
            client.post(
                "/approvals/run-1/decision",
                json={"approved": True, "args_digest": DIGEST_A},
            )
        assert not any("unbound" in r.getMessage() for r in caplog.records)


def test_the_request_schema_documents_the_binding_fields() -> None:
    schema = approvals_module.ApprovalDecision.model_json_schema()
    assert {"tool_name", "args_digest"} <= set(schema["properties"])
    assert schema["required"] == ["approved"]
