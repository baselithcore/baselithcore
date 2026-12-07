"""The shared recorder for changes the system makes to its own behaviour."""

from __future__ import annotations

import pytest

from baselith.core.context import reset_user_context, set_user_context
from baselith.core.observability import audit as audit_module
from baselith.core.observability.audit import (
    AuditEventType,
    flush_pending_audit_events,
)
from baselith.core.observability.self_modify import audit_self_modification

pytestmark = [pytest.mark.unit]


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list = []

    async def write(self, event) -> None:
        self.events.append(event)


@pytest.fixture
def audit_sink(monkeypatch):
    sink = _RecordingSink()
    logger = audit_module.AuditLogger(sinks=[sink])
    monkeypatch.setattr(audit_module, "get_audit_logger", lambda: logger)
    return sink


async def test_records_before_after_reason_and_system_actor(audit_sink):
    audit_self_modification(
        AuditEventType.SELF_MODIFY_APPLY,
        resource="routing:summarization",
        action="routing.override",
        before="m-a",
        after="m-b",
        reason="challenger beat the incumbent",
        actor="system:x",
    )
    await flush_pending_audit_events()

    (event,) = audit_sink.events
    assert event.event_type is AuditEventType.SELF_MODIFY_APPLY
    assert event.resource == "routing:summarization"
    assert event.action == "routing.override"
    assert event.details == {
        "before": "m-a",
        "after": "m-b",
        "reason": "challenger beat the incumbent",
        "actor": "system:x",
    }
    # A component acting on its own is not attributed to whichever user's
    # request happened to trigger the change.
    assert event.user_id == "system:x"
    assert event.success is True


async def test_unstated_actor_is_the_user_bound_to_the_request(audit_sink):
    token = set_user_context("u1")
    try:
        audit_self_modification(
            AuditEventType.SELF_MODIFY_APPLY,
            resource="prompt:greet",
            action="prompt.promote",
            before="1",
            after="2",
            reason="promoted",
        )
        await flush_pending_audit_events()
    finally:
        reset_user_context(token)

    (event,) = audit_sink.events
    assert event.user_id == "u1"
    assert event.details["actor"] == "user:u1"


async def test_unstated_actor_outside_a_request_is_marked_unattributed(audit_sink):
    audit_self_modification(
        AuditEventType.SELF_MODIFY_APPLY,
        resource="prompt:greet",
        action="prompt.promote",
        before=None,
        after="1",
        reason="promoted",
    )
    await flush_pending_audit_events()

    (event,) = audit_sink.events
    assert event.user_id is None
    assert event.details["actor"] == "system:unattributed"


async def test_extra_details_cannot_override_the_reserved_keys(audit_sink):
    audit_self_modification(
        AuditEventType.SELF_MODIFY_REJECT,
        resource="r",
        action="a",
        before=1,
        after=2,
        reason="real reason",
        actor="system:x",
        details={"reason": "forged", "before": "forged", "score": 0.5},
        success=False,
    )
    await flush_pending_audit_events()

    (event,) = audit_sink.events
    assert event.details["reason"] == "real reason"
    assert event.details["before"] == 1
    assert event.details["score"] == 0.5
    assert event.success is False


def test_rejects_an_event_outside_the_self_modify_family():
    with pytest.raises(ValueError, match="self_modify"):
        audit_self_modification(
            AuditEventType.DATA_WRITE,
            resource="r",
            action="a",
            before=None,
            after=None,
            reason="r",
        )


async def test_a_failing_sink_never_raises(monkeypatch):
    class _Boom:
        async def write(self, event) -> None:
            raise RuntimeError("sink down")

    logger = audit_module.AuditLogger(sinks=[_Boom()])
    monkeypatch.setattr(audit_module, "get_audit_logger", lambda: logger)

    audit_self_modification(
        AuditEventType.SELF_MODIFY_APPLY,
        resource="r",
        action="a",
        before=None,
        after=None,
        reason="r",
        actor="system:x",
    )
    await flush_pending_audit_events()


def test_a_disabled_audit_logger_records_nothing_and_does_not_raise(monkeypatch):
    sink = _RecordingSink()
    logger = audit_module.AuditLogger(sinks=[sink])
    logger.enabled = False
    monkeypatch.setattr(audit_module, "get_audit_logger", lambda: logger)

    audit_self_modification(
        AuditEventType.SELF_MODIFY_APPLY,
        resource="r",
        action="a",
        before=None,
        after=None,
        reason="r",
        actor="system:x",
    )
    assert sink.events == []


def test_works_without_a_running_event_loop():
    # A worker thread or a sync CLI path: the event degrades to the logger
    # representation inside ``audit_emit`` and the helper still returns None.
    assert (
        audit_self_modification(
            AuditEventType.SELF_MODIFY_ROLLBACK,
            resource="r",
            action="a",
            before="x",
            after="y",
            reason="r",
            actor="system:x",
        )
        is None
    )


async def test_a_system_actor_event_carries_no_request_tenant(audit_sink):
    from baselith.core.context import reset_tenant_context, set_tenant_context

    token = set_tenant_context("tenant-A")
    try:
        audit_self_modification(
            AuditEventType.SELF_MODIFY_APPLY,
            resource="routing:summarization",
            action="routing.override",
            before="m-a",
            after="m-b",
            reason="r",
            actor="system:routing_scoreboard",
        )
        await flush_pending_audit_events()
    finally:
        reset_tenant_context(token)

    (event,) = audit_sink.events
    assert event.tenant_id is None
    assert event.user_id == "system:routing_scoreboard"


async def test_a_user_actor_event_keeps_the_request_tenant(audit_sink):
    from baselith.core.context import reset_tenant_context, set_tenant_context

    token = set_tenant_context("tenant-A")
    user = set_user_context("admin-1")
    try:
        audit_self_modification(
            AuditEventType.SELF_MODIFY_APPLY,
            resource="prompt:greet",
            action="prompt.promote",
            before="1",
            after="2",
            reason="r",
        )
        await flush_pending_audit_events()
    finally:
        reset_user_context(user)
        reset_tenant_context(token)

    (event,) = audit_sink.events
    assert event.tenant_id == "tenant-A"
    assert event.user_id == "admin-1"
