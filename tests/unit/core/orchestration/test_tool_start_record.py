"""What a call leaves on the audit trail before it is made.

The record of how a call ended cannot be written by a process that was killed while
the call was out. A call that can have an effect is therefore announced first, on
the sink, under an id the closing record repeats.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import baselith.core.observability.audit as audit_module
from baselith.core.mcp.server import MCPServer
from baselith.core.observability.audit_chain import SQLiteAuditSink
from baselith.core.orchestration.governed_call import (
    NOT_MADE,
    ToolCallRecord,
    gate_call,
    governed_call,
)
from tests.unit.core.orchestration._tool_surfaces import FULL, _inbound

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[4]

#: A process killed by the tool it is running: no handler, no flush, no exit hook.
_KILLED = """
import asyncio, os, pathlib, sys
from baselith.core.observability import audit
from baselith.core.observability.audit_chain import SQLiteAuditSink
from baselith.core.orchestration.governed_call import governed_call

async def pay(_args):
    pathlib.Path(sys.argv[2]).write_text("paid")
    os._exit(9)

audit.set_audit_logger(audit.AuditLogger([SQLiteAuditSink(pathlib.Path(sys.argv[1]))]))
context = {"run_id": "run-1", "tenant_id": "acme", "agent_id": "buyer"}
asyncio.run(governed_call(context, "pay", sys.argv[3], pay, args={"amount": 3}))
"""


def _trail(path: Path) -> list[dict[str, Any]]:
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(r) for r in db.execute("SELECT * FROM audit_log ORDER BY seq")]
    return [{**row, "details": json.loads(row["details"])} for row in rows]


@pytest.fixture
def trail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "audit.db"
    logger = audit_module.AuditLogger([SQLiteAuditSink(path)])
    monkeypatch.setattr(audit_module, "_audit_logger", logger)
    yield path


def _killed(tmp_path: Path, category: str) -> list[dict[str, Any]]:
    path, effect = tmp_path / "audit.db", tmp_path / "effect"
    done = subprocess.run(
        [sys.executable, "-c", _KILLED, str(path), str(effect), category],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 9, done.stderr
    assert effect.read_text() == "paid"
    return _trail(path)


def test_a_process_killed_in_the_middle_of_an_effect_leaves_its_start(
    tmp_path: Path,
) -> None:
    (row,) = _killed(tmp_path, "external_side_effect")
    assert (row["event_type"], row["resource"]) == ("tool.start", "pay")
    assert (row["action"], row["tenant_id"]) == ("external_side_effect", "acme")
    details = row["details"]
    assert (details["run_id"], details["agent_id"]) == ("run-1", "buyer")
    assert details["call_id"]
    assert details["args_digest"]
    assert "outcome" not in details, "nobody saw it end"


async def test_the_start_is_committed_before_the_call_is_made(trail: Path) -> None:
    during: list[dict[str, Any]] = []

    async def pay(_args: Any) -> str:
        during.extend(_trail(trail))
        return "paid"

    await governed_call(None, "pay", "mutating", pay)

    assert [r["event_type"] for r in during] == ["tool.start"]
    start, end = _trail(trail)
    assert (end["event_type"], end["details"]["outcome"]) == ("tool.invoke", "success")
    assert start["details"]["call_id"] == end["details"]["call_id"]
    # A call outside any run is given an id, and both records carry the same one.
    assert start["details"]["run_id"] == end["details"]["run_id"]


async def test_a_read_keeps_its_single_record(trail: Path) -> None:
    async def read(_args: Any) -> str:
        assert not trail.exists() or _trail(trail) == []
        return "text"

    await governed_call(None, "read", "read_only", read)
    (row,) = _trail(trail)
    assert row["event_type"] == "tool.invoke"
    assert row["details"]["call_id"]


async def test_an_undeclared_category_counts_as_an_effect(trail: Path) -> None:
    async def act(_args: Any) -> str:
        return "ok"

    await governed_call(None, "act", "no_such_category", act)
    assert [r["event_type"] for r in _trail(trail)] == ["tool.start", "tool.invoke"]


async def test_a_call_allowed_and_never_made_closes_its_start(trail: Path) -> None:
    record = ToolCallRecord()
    await gate_call(None, "pay", "mutating", record=record)
    record.abandon(NOT_MADE)
    await audit_module.flush_pending_audit_events()

    start, end = _trail(trail)
    assert (start["event_type"], end["event_type"]) == ("tool.start", "tool.blocked")
    assert start["details"]["call_id"] == end["details"]["call_id"]


async def test_a_task_cancelled_before_its_first_step_leaves_its_start(
    trail: Path,
) -> None:
    ran: list[int] = []

    async def send() -> str:
        ran.append(1)
        return "sent"

    server = MCPServer(name="s", autonomy_policy=FULL)
    server.register_tool(
        "send",
        "d",
        {"type": "object"},
        send,
        category="external_side_effect",
        long_running=True,
    )
    started: list[Any] = []
    create = asyncio.create_task

    def cancelled_at_once(coro: Any, **options: Any) -> Any:
        task = create(coro, **options)
        task.cancel()
        started.append(task)
        return task

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "baselith.core.mcp.task_handlers.asyncio.create_task", cancelled_at_once
        )
        await server.handle_message(_inbound("send", as_task=True))
    await asyncio.gather(*started, return_exceptions=True)

    assert started, "the task was created, then cancelled before it ran"
    assert ran == []
    (row,) = [r for r in _trail(trail) if r["resource"] == "send"]
    assert row["event_type"] == "tool.start"


async def test_a_call_cancelled_while_it_is_announced_is_never_made(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[Any] = []
    writing = asyncio.Event()

    class Slow:
        async def write(self, event: Any) -> None:
            events.append(event)
            if event.event_type == "tool.start":
                writing.set()
                await asyncio.sleep(60)

    monkeypatch.setattr(
        audit_module, "_audit_logger", audit_module.AuditLogger([Slow()])
    )
    ran: list[int] = []

    async def pay(_args: Any) -> None:
        ran.append(1)

    task = asyncio.create_task(governed_call(None, "pay", "mutating", pay))
    await writing.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await audit_module.flush_pending_audit_events()

    assert ran == []
    assert [e.event_type for e in events] == ["tool.start", "tool.blocked"]
