"""A queued agent run that pauses for approval is not reported as completed.

Regression: the job marked a paused run ``completed`` (the pause notice as its
answer) and emitted ``agent.completed``, so a poller stopped and a webhook
subscriber treated the notice as the run's answer.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.task_queue.jobs import agent_run as job_module
from baselith.core.task_queue.status import TaskStatus, TaskTracker

pytestmark = [pytest.mark.unit]


class _Tracker(TaskTracker):
    """The real tracker with ``set_status`` recorded instead of written."""

    def __init__(self) -> None:
        super().__init__(conn=None)  # type: ignore[arg-type]
        self.calls: list[tuple[str, TaskStatus, dict[str, Any]]] = []

    def set_status(self, task_id, status, **kwargs):  # type: ignore[override]
        self.calls.append((task_id, status, kwargs))


class _Webhooks:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, event_type, data, *, tenant_id="default"):
        self.emitted.append((event_type, data))
        return []


class _PausedResponse:
    answer = "run 'r-1' paused awaiting approval — record a decision and resume"
    metadata: dict[str, Any] = {}
    awaiting_approval = True
    run_id = "r-1"
    pending_approval = {"tool_name": "wipe", "category": "destructive"}


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> tuple[_Tracker, _Webhooks]:
    tracker, webhooks = _Tracker(), _Webhooks()
    monkeypatch.setattr(job_module, "_get_tracker", lambda: tracker)
    monkeypatch.setattr(job_module, "_get_webhooks", lambda: webhooks)
    return tracker, webhooks


def test_a_paused_run_is_recorded_awaiting_approval(
    harness: tuple[_Tracker, _Webhooks], monkeypatch: pytest.MonkeyPatch
) -> None:
    tracker, webhooks = harness

    async def fake_chat(req: Any, **_: Any) -> _PausedResponse:
        return _PausedResponse()

    monkeypatch.setattr(job_module, "_handle_chat", fake_chat)

    result = job_module.run_agent_task("wipe staging")

    assert result["awaiting_approval"] is True and result["run_id"] == "r-1"
    assert result["pending_approval"] == {
        "tool_name": "wipe",
        "category": "destructive",
    }
    statuses = [status for _, status, _ in tracker.calls]
    assert statuses == [TaskStatus.RUNNING, TaskStatus.AWAITING_APPROVAL]
    assert TaskStatus.COMPLETED not in statuses
    _, _, recorded = tracker.calls[-1]
    assert recorded["result"] == result and "r-1" in recorded["message"]
    assert [event for event, _ in webhooks.emitted] == ["agent.awaiting_approval"]
    assert webhooks.emitted[0][1]["run_id"] == "r-1"


def test_awaiting_approval_releases_the_tenant_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The paused job holds no worker, so it stops counting as in flight."""
    from baselith.core.task_queue import status as status_module

    released: list[str] = []

    class _Pipe:
        def __enter__(self) -> _Pipe:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

        def hset(self, *_: Any, **__: Any) -> None: ...

        def expire(self, *_: Any) -> None: ...

        def execute(self) -> None: ...

    class _Conn:
        def pipeline(self, transaction: bool = False) -> _Pipe:
            return _Pipe()

    tracker = TaskTracker(conn=_Conn())  # type: ignore[arg-type]
    monkeypatch.setattr(status_module, "_tenant_cap_enabled", lambda: True)
    monkeypatch.setattr(tracker, "_release_inflight", released.append)

    tracker.set_status("job-1", TaskStatus.RUNNING)
    tracker.set_status("job-1", TaskStatus.AWAITING_APPROVAL)

    assert released == ["job-1"]
