"""An audit event raised while a run executes names the run."""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.context import run_scope
from baselith.core.observability import audit
from baselith.core.observability.audit import AuditEventType, AuditLogger

pytestmark = pytest.mark.unit


@pytest.fixture
def details(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any] | None]:
    """The details of every event, in both ways of recording one."""
    seen: list[dict[str, Any] | None] = []

    async def log_event(self: AuditLogger, event: Any) -> None:
        seen.append(event.details)

    monkeypatch.setattr(AuditLogger, "log_event", log_event)
    monkeypatch.setattr(
        audit, "dispatch_event", lambda logger, event: seen.append(event.details)
    )
    logger = AuditLogger()
    logger._enabled = True
    monkeypatch.setattr(audit, "get_audit_logger", lambda: logger)
    return seen


async def _emit(details: dict[str, Any] | None) -> None:
    await audit.get_audit_logger().log(AuditEventType.DATA_READ, details=details)
    audit.audit_emit(AuditEventType.DATA_READ, details=details)


async def test_the_run_is_named(details: list[Any]) -> None:
    with run_scope("run-1"):
        await _emit({"table": "orders"})
        await _emit(None)
    assert [d["run_id"] for d in details] == ["run-1"] * 4
    assert details[0]["table"] == "orders"


async def test_what_the_call_site_says_wins(details: list[Any]) -> None:
    with run_scope("run-1"):
        await _emit({"run_id": "the-run-acted-on"})
    assert {d["run_id"] for d in details} == {"the-run-acted-on"}


async def test_outside_a_run_nothing_is_invented(details: list[Any]) -> None:
    await _emit({"table": "orders"})
    assert all("run_id" not in d for d in details)
