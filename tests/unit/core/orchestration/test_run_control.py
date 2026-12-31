"""An operator can stop a live run, and the stop is a result, not a torn task.

``RunControl`` registers the task that executes each orchestrated attempt.
``request_cancel`` cancels it through ordinary ``asyncio`` cancellation, so an
in-flight model call or async tool stops where it awaits. The failure path then
*absorbs* that one cancellation (``uncancel``) and returns a structured
"cancelled" result — the caller of ``process()`` is very often the HTTP request
that carried the cancel, and re-raising would drop its connection. Every other
cancellation (a client leaving, a shutdown, a second canceller) still
propagates.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest

from baselith.core.api.events import EventType
from baselith.core.orchestration.checkpoint import (
    STATUS_FAILED,
    STATUS_RUNNING,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.mixins.execution import ExecutionMixin
from baselith.core.orchestration.run_control import (
    RunControl,
    get_run_control,
    reset_run_control,
)
from baselith.core.orchestration.run_events import (
    get_run_event_stream,
    reset_run_event_stream,
)

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _fresh_singletons():
    reset_run_control()
    reset_run_event_stream()
    yield
    reset_run_control()
    reset_run_event_stream()


class _Parked:
    """A handler parked on an await, like a model call or an async tool."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.interrupted = False

    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.interrupted = True
            raise
        return {"response": "never"}


class _Orchestrator(ExecutionMixin):
    def __init__(self, handler: Any, store: Any, classify_delay: float = 0.0) -> None:
        self.memory_manager = None
        self.human_intervention = None
        self.feedback_collector = None
        self.contract_validator = None
        self.checkpoint_store = store
        self._flow_handlers = {"qa": handler}
        self._stream_handlers = {}
        self._memory_write_tasks = set()
        self._memory_write_sem = None
        self._classify_delay = classify_delay
        self.classifying = asyncio.Event()

    async def classify_intent_async(self, query: str) -> str:
        self.classifying.set()
        await asyncio.sleep(self._classify_delay)
        return "qa"


async def _run_until_started(
    orchestrator: _Orchestrator, run_id: str, handler: _Parked
) -> asyncio.Task[dict[str, Any]]:
    task = asyncio.ensure_future(orchestrator.process("do it", {}, "qa", run_id=run_id))
    await asyncio.wait_for(handler.started.wait(), timeout=5)
    return task


async def test_operator_cancel_returns_a_cancelled_result() -> None:
    store = InMemoryCheckpointStore()
    handler = _Parked()
    orchestrator = _Orchestrator(handler, store)
    events = get_run_event_stream().subscribe("run-a")
    task = await _run_until_started(orchestrator, "run-a", handler)
    control = get_run_control()
    assert control.is_local("run-a")

    assert control.request_cancel("run-a", "no longer needed") == "signalled"
    result = await asyncio.wait_for(task, timeout=5)

    assert result["cancelled"] is True and result["error"] is True
    assert result["response"] == "Run cancelled."
    assert result["run_id"] == "run-a"
    # The in-flight await was interrupted, the task itself was not left cancelled.
    assert handler.interrupted is True
    assert task.cancelled() is False
    # The cancellation was withdrawn (``uncancel``), not merely caught: a task
    # that swallows one and keeps its count would confuse every enclosing
    # ``asyncio.timeout`` / ``TaskGroup`` on its way out.
    assert task.cancelling() == 0
    checkpoint = await store.load("run-a")
    assert checkpoint is not None
    assert checkpoint.status == STATUS_FAILED and checkpoint.error == "cancelled"
    assert not control.is_local("run-a")
    seen = []
    while not events._queue.empty():
        seen.append(events._queue.get_nowait())
    assert seen[-1].type is EventType.ERROR
    assert seen[-1].data["error"] == "cancelled"
    events.close()


async def test_a_repeated_cancel_does_not_cancel_the_task_twice() -> None:
    store = InMemoryCheckpointStore()
    handler = _Parked()
    orchestrator = _Orchestrator(handler, store)
    task = await _run_until_started(orchestrator, "run-b", handler)
    control = get_run_control()

    assert control.request_cancel("run-b") == "signalled"
    assert control.request_cancel("run-b") == "signalled"
    # Two cancellations would make the second look like someone else's.
    assert task.cancelling() == 1
    assert control.cancel_requested("run-b") is True
    result = await asyncio.wait_for(task, timeout=5)
    assert result["cancelled"] is True


async def test_another_canceller_makes_it_an_ordinary_cancellation() -> None:
    """The negative case: the operator's cancel is only absorbed when it is the
    task's sole cancellation. A client leaving at the same time must still
    propagate, or the structured-concurrency contract breaks."""
    store = InMemoryCheckpointStore()
    handler = _Parked()
    orchestrator = _Orchestrator(handler, store)
    task = await _run_until_started(orchestrator, "run-c", handler)

    get_run_control().request_cancel("run-c")
    task.cancel()  # a second, unrelated canceller
    with pytest.raises(asyncio.CancelledError):
        await task

    checkpoint = await store.load("run-c")
    assert checkpoint is not None
    assert checkpoint.status == STATUS_FAILED and checkpoint.error == "cancelled"


async def test_a_plain_cancellation_is_not_absorbed() -> None:
    store = InMemoryCheckpointStore()
    handler = _Parked()
    orchestrator = _Orchestrator(handler, store)
    task = await _run_until_started(orchestrator, "run-d", handler)

    task.cancel()  # a disconnect: nobody asked through the registry
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not get_run_control().is_local("run-d")


async def test_without_the_absorption_the_cancel_tears_the_task(monkeypatch) -> None:
    """Pins what the conversion buys: with it disabled (the ``uncancel`` removed)
    an operator's cancel surfaces as a cancelled task — a dropped connection
    for the request that carried it."""
    monkeypatch.setattr(RunControl, "absorb_cancel", lambda self, run_id: False)
    store = InMemoryCheckpointStore()
    handler = _Parked()
    orchestrator = _Orchestrator(handler, store)
    task = await _run_until_started(orchestrator, "run-e", handler)

    get_run_control().request_cancel("run-e")
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_cancel_while_the_intent_is_being_resolved() -> None:
    """The first await of a run is memory recall and intent classification: a
    cancel landing there must be recorded like any other, or the run stays
    ``running`` and the recovery sweep resurrects it."""
    store = InMemoryCheckpointStore()
    orchestrator = _Orchestrator(_Parked(), store, classify_delay=30.0)
    task = asyncio.ensure_future(
        orchestrator.process("do it", {}, None, run_id="run-f")
    )
    await asyncio.wait_for(orchestrator.classifying.wait(), timeout=5)

    assert get_run_control().request_cancel("run-f") == "signalled"
    result = await asyncio.wait_for(task, timeout=5)

    assert result["cancelled"] is True
    checkpoint = await store.load("run-f")
    assert checkpoint is not None
    assert checkpoint.status == STATUS_FAILED and checkpoint.error == "cancelled"


async def test_a_tool_on_a_thread_is_not_interrupted() -> None:
    """The documented limit: awaiting a thread stops, the thread does not."""
    release, done = threading.Event(), threading.Event()
    started = asyncio.Event()
    loop = asyncio.get_running_loop()

    def blocking() -> None:
        loop.call_soon_threadsafe(started.set)
        release.wait(timeout=10)
        done.set()

    class _ThreadTool:
        async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
            await asyncio.to_thread(blocking)
            return {"response": "never"}

    store = InMemoryCheckpointStore()
    orchestrator = _Orchestrator(_ThreadTool(), store)
    task = asyncio.ensure_future(
        orchestrator.process("do it", {}, "qa", run_id="run-g")
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        get_run_control().request_cancel("run-g")
        result = await asyncio.wait_for(task, timeout=5)
        assert result["cancelled"] is True
        assert not done.is_set()  # the thread is still working
    finally:
        release.set()
    assert await asyncio.to_thread(done.wait, 5)  # …and finishes on its own


async def test_a_drain_is_not_an_operator_cancel(monkeypatch) -> None:
    """During a shutdown the run is handed over (resumable), not cancelled."""
    monkeypatch.setattr("baselith.core.lifecycle.drain.is_draining", lambda: True)
    store = InMemoryCheckpointStore()
    handler = _Parked()
    orchestrator = _Orchestrator(handler, store)
    task = await _run_until_started(orchestrator, "run-h", handler)

    get_run_control().request_cancel("run-h")
    with pytest.raises(asyncio.CancelledError):
        await task
    checkpoint = await store.load("run-h")
    assert checkpoint is not None
    assert checkpoint.status == STATUS_RUNNING  # yielded for shutdown, resumable


async def test_a_run_without_a_checkpoint_store_is_not_addressable() -> None:
    handler = _Parked()
    orchestrator = _Orchestrator(handler, None)
    task = await _run_until_started(orchestrator, "run-i", handler)
    try:
        assert get_run_control().request_cancel("run-i") == "unknown"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


class _Manager:
    """The part of a CheckpointManager the registry reads."""

    def __init__(self, run_id: str, status: str, owner: str | None) -> None:
        self.run_id = run_id
        self.owner = owner
        self.checkpoint = type(
            "_Cp", (), {"status": status, "tenant_id": "t1", "run_id": run_id}
        )()


async def test_unknown_run_is_unknown() -> None:
    assert RunControl().request_cancel("nope") == "unknown"
    assert RunControl().absorb_cancel("nope") is False
    assert RunControl().absorb_cancel(None) is False


async def test_a_run_past_its_end_is_finished_not_cancelled() -> None:
    control = RunControl()
    control.attach(_Manager("r1", "completed", "o1"))

    assert control.request_cancel("r1") == "finished"
    assert control.cancel_requested("r1") is False
    assert asyncio.current_task().cancelling() == 0  # type: ignore[union-attr]


async def test_detach_removes_only_the_attempt_that_registered() -> None:
    control = RunControl()
    control.attach(_Manager("r2", "running", "newer-owner"))

    control.detach("r2", "older-owner")  # a stale attempt ending late
    assert control.is_local("r2")
    control.detach("r2", "newer-owner")
    assert not control.is_local("r2")


async def test_absorb_needs_the_registered_task_and_a_single_cancel() -> None:
    control = RunControl()
    done = asyncio.Event()

    async def runner() -> str:
        control.attach(_Manager("r3", "running", None))
        await done.wait()
        return "ok"

    task = asyncio.ensure_future(runner())
    await asyncio.sleep(0)
    assert control.request_cancel("r3") == "signalled"
    # Not the registered task (this is the test's own task): refused.
    assert control.absorb_cancel("r3") is False
    with pytest.raises(asyncio.CancelledError):
        await task
