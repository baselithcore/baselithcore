"""The logger sink writes the audit event as fields, not as a JSON string.

A pre-rendered document in the log message made the redaction pass read all of
it as free text (an unrelated ``session_id`` key sent every audit line through
the full credential regex) and rewrote ``"session_id": null`` into invalid JSON.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from baselith.core.observability import audit as audit_module
from baselith.core.observability.audit import (
    AuditEvent,
    AuditEventType,
    LoggerAuditSink,
    dispatch_event,
)
from baselith.core.observability.redaction import redact_sensitive


def _event() -> AuditEvent:
    return AuditEvent(
        AuditEventType.AUTH_FAILED,
        resource="/api/x",
        action="unauthorized",
        success=False,
        ip_address="203.0.113.9",
        details={"user_agent": "bench/1"},
        tenant_id="default",
    )


async def test_the_sink_logs_a_name_and_fields() -> None:
    logger = MagicMock()
    event = _event()

    await LoggerAuditSink(logger=logger).write(event)

    (call,) = logger.info.call_args_list
    assert call.args == ("audit_event",)
    fields = call.kwargs
    assert fields["event_id"] == event.event_id
    assert fields["event_type"] == "auth.failed"
    assert fields["resource"] == "/api/x"
    assert fields["success"] is False
    assert fields["details"] == {"user_agent": "bench/1"}
    # The log's own ``timestamp`` is kept; the event's instant has its own name.
    assert "timestamp" not in fields
    assert fields["event_timestamp"] == event.timestamp.isoformat()


async def test_every_attribute_of_the_json_form_is_still_present() -> None:
    logger = MagicMock()
    event = _event()

    await LoggerAuditSink(logger=logger).write(event)

    fields = dict(logger.info.call_args.kwargs)
    fields["timestamp"] = fields.pop("event_timestamp")
    assert fields == event.to_dict()


async def test_the_line_survives_the_redaction_pass_as_valid_json() -> None:
    logger = MagicMock()
    await LoggerAuditSink(logger=logger).write(_event())
    entry = {"event": "audit_event", **logger.info.call_args.kwargs}

    redacted = redact_sensitive(None, "info", entry)

    parsed = json.loads(json.dumps(redacted))
    assert parsed["session_id"] is None
    assert parsed["details"] == {"user_agent": "bench/1"}
    assert parsed["ip_address"] == "203.0.113.9"


async def test_a_credential_inside_the_details_is_still_masked() -> None:
    logger = MagicMock()
    event = AuditEvent(
        AuditEventType.CUSTOM,
        details={"token": "abc123", "note": "password=hunter2"},
    )
    await LoggerAuditSink(logger=logger).write(event)
    entry = {"event": "audit_event", **logger.info.call_args.kwargs}

    details = redact_sensitive(None, "info", entry)["details"]

    assert details["token"] == "[REDACTED]"
    assert "hunter2" not in details["note"]


def test_the_no_loop_fallback_uses_the_same_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = MagicMock()
    monkeypatch.setattr(audit_module, "logger", logger)

    dispatch_event(MagicMock(), _event())  # no running loop here

    logger.info.assert_called_once()
    assert logger.info.call_args.args == ("audit_event",)
    assert "event_timestamp" in logger.info.call_args.kwargs
