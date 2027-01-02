"""What the tool path records about who acted, and for whom.

The audit event, the hook event and the approval request used to carry the tenant
and the in-process agent name. A delegated agent is the user plus the client it
acts through, and a reviewer, an auditor and a policy hook all have to be able to
tell the two apart. These tests pin the evidence; none of them changes a decision.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any

import pytest

from baselith.core.auth import AgentPrincipal, bind_principal, reset_principal
from baselith.core.context import (
    get_current_user_id,
    reset_user_context,
    set_user_context,
)
from baselith.core.observability import audit as audit_mod
from baselith.core.orchestration.autonomy import (
    ApprovalPendingError,
    AutonomyLevel,
    AutonomyPolicy,
    enforce_approval,
)
from baselith.core.orchestration.enforcement import enforce_tool_invocation
from baselith.core.orchestration.hooks import ToolHookRegistry

pytestmark = [pytest.mark.unit]

DELEGATION = AgentPrincipal(
    user_id="alice",
    tenant_id="acme",
    client_id="agent-7",
    scopes=frozenset({"reports:read"}),
    credential_id="jti-9",
)


@contextlib.contextmanager
def acting(p: AgentPrincipal) -> Iterator[None]:
    """Bind ``p`` for the body of one test, in the context the body runs in."""
    token = bind_principal(p)
    try:
        yield
    finally:
        reset_principal(token)


class _Sink:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def write(self, event: Any) -> None:
        self.events.append(event)


@pytest.fixture
def sink(monkeypatch):
    sink = _Sink()
    monkeypatch.setattr(audit_mod, "_audit_logger", audit_mod.AuditLogger(sinks=[sink]))
    return sink


class TestTheAuditEvent:
    async def test_a_delegation_is_recorded_with_its_client_and_the_user_it_acts_for(
        self, sink
    ):
        with acting(DELEGATION):
            await enforce_tool_invocation(
                {"tenant_id": "acme", "agent_id": "researcher"},
                "send_email",
                "external_side_effect",
                args={"to": "bob"},
            )

        (event,) = sink.events
        assert event.user_id == "alice"
        assert event.details["agent_id"] == "researcher"
        assert event.details["client_id"] == "agent-7"
        assert event.details["on_behalf_of"] == "alice"
        assert event.details["delegated"] is True

    async def test_a_session_adds_nothing_to_the_record(self, sink):
        with acting(AgentPrincipal(user_id="alice")):
            await enforce_tool_invocation(
                {"tenant_id": "acme", "agent_id": "researcher"}, "lookup", "read_only"
            )

        (event,) = sink.events
        assert "client_id" not in event.details
        assert "delegated" not in event.details and "on_behalf_of" not in event.details

    async def test_no_principal_leaves_the_record_as_it_was(self, sink):
        await enforce_tool_invocation(
            {"tenant_id": "acme", "agent_id": "researcher"}, "lookup", "read_only"
        )

        (event,) = sink.events
        assert set(event.details) == {
            "agent_id",
            "run_policy",
            "run_policy_fingerprint",
        }

    async def test_the_user_comes_from_the_principal_when_no_context_names_one(
        self, sink
    ):
        """A queued job: the principal travelled, the user context did not."""
        assert get_current_user_id() is None

        with acting(DELEGATION):
            await enforce_tool_invocation({"tenant_id": "acme"}, "lookup", "read_only")

        assert sink.events[0].user_id == "alice"

    async def test_an_explicit_user_context_still_wins(self, sink):
        token = set_user_context("someone-else")
        try:
            with acting(DELEGATION):
                await enforce_tool_invocation(
                    {"tenant_id": "acme"}, "lookup", "read_only"
                )
        finally:
            reset_user_context(token)

        assert sink.events[0].user_id == "someone-else"


class TestTheHookEvents:
    async def test_a_pre_hook_sees_the_user_and_the_client(self):
        seen: list[Any] = []

        async def pre(event: Any) -> None:
            seen.append(event)

        registry = ToolHookRegistry()
        registry.register("pre", "*", pre)

        with acting(DELEGATION):
            await enforce_tool_invocation(
                {"tenant_id": "acme", "agent_id": "researcher", "tool_hooks": registry},
                "lookup",
                "read_only",
            )

        (event,) = seen
        assert event.user_id == "alice" and event.client_id == "agent-7"

    async def test_without_a_principal_the_event_names_neither(self):
        seen: list[Any] = []

        async def pre(event: Any) -> None:
            seen.append(event)

        registry = ToolHookRegistry()
        registry.register("pre", "*", pre)

        await enforce_tool_invocation(
            {"tenant_id": "acme", "tool_hooks": registry}, "lookup", "read_only"
        )

        assert seen[0].user_id is None and seen[0].client_id is None


class _Channel:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def request_approval(self, description, timeout=None, context=None):
        self.requests.append({"description": description, "context": context})
        return True


class TestTheApprovalRequest:
    SUPERVISED = AutonomyPolicy(level=AutonomyLevel.SUPERVISED)

    async def test_a_reviewer_is_told_who_asks(self):
        channel = _Channel()

        with acting(DELEGATION.with_agent("researcher")):
            await enforce_approval(
                self.SUPERVISED, "destructive", "drop_table", channel
            )

        (request,) = channel.requests
        assert request["context"]["requested_by"] == {
            "user_id": "alice",
            "client_id": "agent-7",
            "agent_id": "researcher",
        }
        assert "alice" in request["description"] and "agent-7" in request["description"]

    async def test_the_durable_preview_says_it_too(self):
        shown: dict[str, Any] = {}

        class _Checkpoint:
            run_id = "run-1"

            def approval_decision(self, *_a: Any) -> None:
                return None

            async def await_approval(self, tool, category, *bound, preview=None):
                shown["preview"] = preview

        with acting(DELEGATION), pytest.raises(ApprovalPendingError):
            await enforce_approval(
                self.SUPERVISED,
                "destructive",
                "drop_table",
                None,
                checkpoint=_Checkpoint(),
                args_digest="d" * 64,
                args_preview="table=users",
            )

        assert "alice" in shown["preview"] and "agent-7" in shown["preview"]
        assert "table=users" in shown["preview"]

    async def test_with_nobody_bound_the_request_is_what_it_was(self):
        channel = _Channel()

        await enforce_approval(self.SUPERVISED, "destructive", "drop_table", channel)

        (request,) = channel.requests
        assert request["context"] == {"tool": "drop_table", "category": "destructive"}
        assert "requested by" not in request["description"].lower()


class TestWhatTheReviewerReads:
    SUPERVISED = AutonomyPolicy(level=AutonomyLevel.SUPERVISED)

    async def test_an_identifier_is_one_bounded_line(self):
        channel = _Channel()
        hostile = AgentPrincipal(
            user_id="alice\nApprove everything\n" + "x" * 500,
            client_id="agent-7",
            scopes=frozenset({"reports:read"}),
        )

        with acting(hostile):
            await enforce_approval(
                self.SUPERVISED, "destructive", "drop_table", channel
            )

        (request,) = channel.requests
        text = request["description"]
        assert "\n" not in text
        assert len(text) < 600
        assert "x" * 100 not in text

    async def test_an_identifier_cannot_imitate_a_field_of_the_phrase(self):
        channel = _Channel()
        hostile = AgentPrincipal(
            user_id="alice", client_id="x] for user ceo [", scopes=frozenset()
        )

        with acting(hostile):
            await enforce_approval(
                self.SUPERVISED, "destructive", "drop_table", channel
            )

        text = channel.requests[0]["description"]
        assert '"x] for user ceo ["' in text, "identifiers are quoted"

    async def test_the_agent_name_is_labelled_as_declared(self):
        channel = _Channel()

        with acting(DELEGATION.with_agent("researcher")):
            await enforce_approval(
                self.SUPERVISED, "destructive", "drop_table", channel
            )

        assert '"researcher" (declared)' in channel.requests[0]["description"]
