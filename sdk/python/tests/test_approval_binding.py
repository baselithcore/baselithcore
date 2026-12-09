"""Binding a decision to the request the reviewer read (`POST /approvals/{id}/decision`).

``GET /approvals`` returns ``tool_name`` and ``args_digest`` under
``pending_approval``; echoing them makes the server record the decision only if
the run still waits on that request. Omitting both keeps working (deprecated).
"""

import json

import httpx
import pytest
from baselith_sdk import (
    ApprovalDecisionRequest,
    ApprovalDecisionResult,
    AsyncBaselithClient,
    BaselithAPIError,
    BaselithClient,
)
from pydantic import ValidationError

BASE = "https://api.test"
DIGEST = "d" * 64


class _Recorder:
    def __init__(self, *responses: httpx.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]

    def body(self, i: int = -1) -> dict:
        return json.loads(self.requests[i].content)


def _ok(payload: dict) -> httpx.Response:
    return httpx.Response(200, json=payload)


def _problem(code: str) -> httpx.Response:
    return httpx.Response(
        409,
        json={"type": "about:blank", "title": "Conflict", "status": 409, "code": code},
    )


def _sync(rec: _Recorder) -> BaselithClient:
    return BaselithClient(
        BASE, api_key="k", max_retries=0, transport=httpx.MockTransport(rec)
    )


def _async(rec: _Recorder) -> AsyncBaselithClient:
    return AsyncBaselithClient(
        BASE, api_key="k", max_retries=0, transport=httpx.MockTransport(rec)
    )


def test_the_decision_echoes_the_listing_values():
    rec = _Recorder(
        _ok({"run_id": "r1", "recorded": True, "approved": True, "bound": True})
    )
    with _sync(rec) as c:
        res = c.decide_approval(
            "r1", True, reason="ok", tool_name="send_email", args_digest=DIGEST
        )
    assert rec.body() == {
        "approved": True,
        "reason": "ok",
        "tool_name": "send_email",
        "args_digest": DIGEST,
    }
    assert isinstance(res, ApprovalDecisionResult)
    assert res.bound is True


def test_a_binding_by_name_alone_sends_only_the_name():
    rec = _Recorder(
        _ok({"run_id": "r1", "recorded": True, "approved": False, "bound": True})
    )
    with _sync(rec) as c:
        c.decide_approval("r1", False, tool_name="send_email")
    assert rec.body() == {"approved": False, "tool_name": "send_email"}


def test_omitting_the_binding_still_works_and_sends_neither_field():
    rec = _Recorder(
        _ok({"run_id": "r1", "recorded": True, "approved": True, "bound": False})
    )
    with _sync(rec) as c:
        res = c.decide_approval("r1", True)
    assert rec.body() == {"approved": True}
    assert res.bound is False


def test_a_server_that_predates_bound_still_parses():
    rec = _Recorder(_ok({"run_id": "r1", "recorded": True, "approved": True}))
    with _sync(rec) as c:
        res = c.decide_approval("r1", True)
    assert res.bound is None and res.recorded


@pytest.mark.parametrize(
    "code", ["approval_mismatch", "approval_already_decided", "approval_conflict"]
)
def test_a_409_surfaces_its_code(code):
    rec = _Recorder(_problem(code))
    with _sync(rec) as c:
        with pytest.raises(BaselithAPIError) as caught:
            c.decide_approval("r1", True, tool_name="t", args_digest=DIGEST)
    assert caught.value.status_code == 409
    assert caught.value.code == code


def test_the_request_model_carries_the_two_fields_and_the_server_limits():
    req = ApprovalDecisionRequest(approved=True, tool_name="t", args_digest=DIGEST)
    assert req.model_dump(exclude_none=True) == {
        "approved": True,
        "tool_name": "t",
        "args_digest": DIGEST,
    }
    with pytest.raises(ValidationError):
        ApprovalDecisionRequest(approved=True, tool_name="t" * 201)
    with pytest.raises(ValidationError):
        ApprovalDecisionRequest(approved=True, args_digest="d" * 129)
    with pytest.raises(ValidationError):  # still strict about unknown fields
        ApprovalDecisionRequest(approved=True, run_id="r1")


async def test_the_async_client_binds_the_decision_too():
    rec = _Recorder(
        _ok({"run_id": "r1", "recorded": True, "approved": True, "bound": True})
    )
    async with _async(rec) as c:
        res = await c.decide_approval(
            "r1", True, tool_name="send_email", args_digest=DIGEST
        )
    assert rec.body() == {
        "approved": True,
        "tool_name": "send_email",
        "args_digest": DIGEST,
    }
    assert res.bound is True


async def test_the_async_client_omitting_the_binding_still_works():
    rec = _Recorder(
        _ok({"run_id": "r1", "recorded": True, "approved": True, "bound": False})
    )
    async with _async(rec) as c:
        res = await c.decide_approval("r1", True, approver="alice")
    assert rec.body() == {"approved": True, "approver": "alice"}
    assert res.bound is False


async def test_the_async_client_surfaces_a_mismatch():
    rec = _Recorder(_problem("approval_mismatch"))
    async with _async(rec) as c:
        with pytest.raises(BaselithAPIError) as caught:
            await c.decide_approval("r1", True, tool_name="t", args_digest=DIGEST)
    assert caught.value.code == "approval_mismatch"


def test_a_decision_is_still_sent_once_with_an_idempotency_key():
    rec = _Recorder(
        _ok({"run_id": "r1", "recorded": True, "approved": True, "bound": True})
    )
    with _sync(rec) as c:
        c.decide_approval(
            "r1", True, tool_name="t", args_digest=DIGEST, idempotency_key="k-1"
        )
    assert rec.requests[0].headers["idempotency-key"] == "k-1"
