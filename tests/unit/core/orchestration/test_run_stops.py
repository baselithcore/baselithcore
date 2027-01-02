"""An administrator's stop: what it covers, when it holds, who vouches for it.

Two processes on a real Redis are in ``tests/integration/test_run_stop_redis.py``;
here one process and a Redis made of a dict.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from baselith.core.agent import Agent
from baselith.core.orchestration import run_stops
from baselith.core.orchestration.checkpoint import (
    STATUS_FAILED,
    STATUS_RUNNING,
    Checkpoint,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_lease import process_id
from baselith.core.orchestration.enforcement import enforce_tool_invocation
from baselith.core.orchestration.idempotency import InMemoryToolLedger
from baselith.core.orchestration.limits import LoopBudget
from baselith.core.orchestration.mixins.execution import ExecutionMixin
from baselith.core.orchestration.run_control import (
    RunStoppedError,
    get_run_control,
    reset_run_control,
)
from baselith.core.orchestration.run_stops import (
    STOPS_KEY,
    RunStop,
    StopChannelOffError,
    StopFlags,
    StopStoreError,
    lift_stop,
    list_stops,
    set_stop,
)
from baselith.core.reasoning.react_tools import ToolDefinition
from baselith.core.services.llm.tool_calling import LLMResult
from tests.unit.core.agent.test_agent_messages import _call, _service
from tests.unit.core.orchestration._fake_run_redis import FakePipeline

pytestmark = [pytest.mark.unit]


class _Redis:
    """The hash commands the stops use."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.down = False

    def _hash(self, key: str) -> dict[str, str]:
        if self.down:
            raise ConnectionError("redis down")
        return self.hashes.setdefault(key, {})

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self._hash(key))

    async def hset(
        self,
        key: str,
        field: str | None = None,
        value: str | None = None,
        mapping: dict[str, str] | None = None,
    ) -> None:
        self._hash(key).update(mapping or {str(field): str(value)})

    async def hdel(self, key: str, field: str) -> None:
        self._hash(key).pop(field, None)

    async def hincrby(self, key: str, field: str, by: int) -> None:
        self._hash(key)[field] = str(int(self._hash(key).get(field, 0)) + by)

    def pipeline(self, transaction: bool = True) -> FakePipeline:
        return FakePipeline(self)


class _Bridge:
    """The bridge of a deployment with this process and ``others`` listening."""

    def __init__(self, redis: _Redis, others: int = 0) -> None:
        self.stops = StopFlags(redis, fail_closed=False)
        self.others = others

    async def announce_stops(self) -> tuple[int, list[dict[str, Any]]]:
        await self.stops.refresh()
        get_run_control().apply_stops()
        return 1 + self.others, [{"process": process_id()}]


@pytest.fixture
def redis() -> _Redis:
    return _Redis()


@pytest.fixture(autouse=True)
def bridge(monkeypatch: pytest.MonkeyPatch, redis: _Redis) -> Any:
    reset_run_control()
    bridge = _Bridge(redis)
    get_run_control().stops = bridge.stops
    monkeypatch.setattr(run_stops, "_CONFIRM_DELAYS", (0.0, 0.01))
    monkeypatch.setattr(
        "baselith.core.orchestration.run_events_bridge._active_bridge", bridge
    )
    yield bridge
    reset_run_control()


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []

    class _Recorder:
        async def log(self, event_type: Any, **kwargs: Any) -> None:
            records.append({"event": event_type.value, **kwargs})

    monkeypatch.setattr("baselith.core.observability.audit.get_audit_logger", _Recorder)
    return records


class _Steps:
    """A handler that steps until somebody stops it."""

    def __init__(self) -> None:
        self.steps = 0
        self.stepped = asyncio.Event()

    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        for _ in range(3 if query == "short" else 1000):
            await enforce_tool_invocation(context, "step")
            self.steps += 1
            self.stepped.set()
            await asyncio.sleep(0.005)
        return {"response": "done"}


class _Orchestrator(ExecutionMixin):
    def __init__(self, handler: Any, store: Any) -> None:
        self.memory_manager = None
        self.human_intervention = None
        self.feedback_collector = None
        self.contract_validator = None
        self.checkpoint_store = store
        self._flow_handlers = {"track": handler}
        self._stream_handlers: dict[str, Any] = {}
        self._memory_write_tasks: set[Any] = set()
        self._memory_write_sem = None
        self.classified = 0

    async def classify_intent_async(self, query: str) -> str:
        self.classified += 1
        return "track"

    def run(self, query: str, run_id: str, tenant: str) -> asyncio.Task[Any]:
        from baselith.core.context import reset_tenant_context, set_tenant_context

        token = set_tenant_context(tenant)
        try:
            return asyncio.create_task(self.process(query, {}, run_id=run_id))
        finally:
            reset_tenant_context(token)


async def _stop(store: Any = None, **scope: Any) -> Any:
    return await set_stop(store, principal="root", **scope)


# -- what it covers ----------------------------------------------------------


@pytest.mark.parametrize(
    ("scope", "stopped"),
    [
        ({}, {"acme", "globex"}),
        ({"tenant_id": "acme"}, {"acme"}),
        ({"agent": "track"}, {"acme", "globex"}),
        ({"agent": "track", "tenant_id": "globex"}, {"globex"}),
        ({"agent": "another"}, set()),
    ],
    ids=["global", "tenant", "agent", "agent-of-tenant", "other-agent"],
)
@pytest.mark.parametrize("durable", [True, False], ids=["checkpoint", "no-checkpoint"])
async def test_a_stop_ends_the_runs_in_its_scope_and_no_other(
    durable: bool, scope: dict[str, str], stopped: set[str]
) -> None:
    store = InMemoryCheckpointStore() if durable else None
    handlers = {tenant: _Steps() for tenant in ("acme", "globex")}
    runs = {
        tenant: _Orchestrator(handler, store).run("go", f"run-{tenant}", tenant)
        for tenant, handler in handlers.items()
    }
    for handler in handlers.values():
        await asyncio.wait_for(handler.stepped.wait(), 5)

    report = await _stop(store, **scope)
    at_stop = {tenant: handler.steps for tenant, handler in handlers.items()}
    await asyncio.sleep(0.05)

    assert report.confirmed
    assert {tenant for tenant, run in runs.items() if run.done()} == stopped
    for tenant in stopped:
        assert handlers[tenant].steps <= at_stop[tenant] + 1
        assert runs[tenant].result()["error"] is True
        if store is not None:
            checkpoint = await store.load(f"run-{tenant}")
            assert checkpoint is not None
            assert (checkpoint.status, checkpoint.error) == (STATUS_FAILED, "cancelled")
    for run in runs.values():
        run.cancel()
    await asyncio.gather(*runs.values(), return_exceptions=True)


@pytest.mark.parametrize("durable", [True, False], ids=["checkpoint", "no-checkpoint"])
@pytest.mark.parametrize("scope", [{}, {"agent": "track"}], ids=["global", "agent"])
async def test_it_holds_for_what_starts_later_until_it_is_lifted(
    durable: bool, scope: dict[str, str]
) -> None:
    store = InMemoryCheckpointStore() if durable else None
    handler = _Steps()
    orchestrator = _Orchestrator(handler, store)
    report = await _stop(store, **scope)

    refused = await orchestrator.run("short", "r-1", "acme")
    assert refused["error"] is True and handler.steps == 0
    if durable and not scope:
        assert orchestrator.classified == 0  # not even the model call before it

    await lift_stop(report.stop, principal="root")
    assert await list_stops() == []
    answered = await orchestrator.run("short", "r-2", "acme")
    assert answered["response"] == "done"


async def test_a_stop_for_an_agent_finds_the_run_that_waits_in_it() -> None:
    """No tool call and no loop step ahead: the run has to be found by its agent."""
    waiting = asyncio.Event()

    class _Waits:
        async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
            waiting.set()
            await asyncio.Event().wait()
            return {}

    store = InMemoryCheckpointStore()
    run = _Orchestrator(_Waits(), store).run("go", "run-w", "acme")
    await asyncio.wait_for(waiting.wait(), 5)
    await _stop(store, agent="track")
    assert (await asyncio.wait_for(run, 5))["error"] is True


def test_the_id_follows_the_scope() -> None:
    assert RunStop(reason="a").stop_id == RunStop(reason="b").stop_id == "global"
    scopes = [
        RunStop(tenant_id="a"),
        RunStop(agent="a"),
        RunStop(tenant_id="a", agent="b"),
        RunStop(tenant_id="b", agent="a"),
    ]
    assert len({stop.stop_id for stop in scopes}) == len(scopes)


async def test_a_loop_outside_any_request_is_stopped_at_its_next_step() -> None:
    budget = LoopBudget()
    budget.tick()
    await _stop()
    with pytest.raises(RunStoppedError, match="stopped by an administrator"):
        budget.tick()
    assert budget.iterations == 1


async def test_an_effect_in_flight_is_left_as_unknown() -> None:
    """The payment may have been taken: nothing may conclude that it was not."""
    ledger, sent = InMemoryToolLedger(), asyncio.Event()
    payments: list[int] = []

    async def pay(amount: int) -> str:
        """Pay."""
        payments.append(amount)
        sent.set()
        await asyncio.Event().wait()
        return "paid"

    tool = ToolDefinition(
        name="pay", fn=pay, description="d", category="external_side_effect"
    )

    model = _service([_call("pay", {"amount": 5}), LLMResult(text="unused")])

    class _Payer:
        async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
            agent = Agent(tools=[tool], llm_service=model, tool_ledger=ledger)
            return {"response": (await agent.run(query, run_id="r-pay")).text}

    store = InMemoryCheckpointStore()
    run = _Orchestrator(_Payer(), store).run("go", "r-pay", "acme")
    await asyncio.wait_for(sent.wait(), 5)

    assert (await _stop(store)).confirmed
    assert (await asyncio.wait_for(run, 5))["cancelled"] is True
    assert payments == [5]
    assert [outcome.status for outcome in ledger._entries.values()] == ["unknown"]


# -- who vouches for it ------------------------------------------------------


async def test_a_process_that_does_not_answer_leaves_it_unconfirmed(
    bridge: _Bridge, audit: list[dict[str, Any]]
) -> None:
    bridge.others = 1
    report = await _stop(reason="incident 7")
    assert not report.confirmed
    assert (report.processes, report.confirmed_processes) == (2, 1)
    # In force all the same: that is what stops the runs it does reach.
    assert [stop.stop_id for stop in await list_stops()] == ["global"]
    [record] = audit
    assert record["event"] == "run.stop"
    assert (record["action"], record["success"]) == ("stop", False)
    assert record["user_id"] == "root"
    assert record["details"]["reason"] == "incident 7"


@pytest.mark.parametrize(
    ("owner", "expires_in", "unconfirmed"),
    [
        ("elsewhere:9:abc", 60, ["r"]),
        ("elsewhere:9:abc", -1, []),
        (f"{process_id()}:abc", 60, []),
    ],
    ids=["another-process", "expired-lease", "this-process"],
)
async def test_a_run_in_a_process_nobody_heard_from_is_named(
    owner: str, expires_in: float, unconfirmed: list[str]
) -> None:
    store = InMemoryCheckpointStore()
    checkpoint = Checkpoint(run_id="r", query="q", status=STATUS_RUNNING)
    checkpoint.tenant_id = "acme"
    checkpoint.owner = owner
    checkpoint.lease_expires_at = time.time() + expires_in
    await store.save(checkpoint)

    report = await _stop(store)
    assert report.unconfirmed_runs == unconfirmed
    assert report.confirmed is not bool(unconfirmed)
    assert (await _stop(store, tenant_id="globex")).confirmed


async def test_runs_that_cannot_be_read_are_not_vouched_for() -> None:
    class _Broken:
        async def list_resumable(self, *args: Any, **kwargs: Any) -> list[str]:
            raise ConnectionError("database down")

    assert not (await _stop(_Broken())).confirmed


async def test_without_the_bridge_it_is_refused(
    monkeypatch: pytest.MonkeyPatch, audit: list[dict[str, Any]], redis: _Redis
) -> None:
    monkeypatch.setattr(
        "baselith.core.orchestration.run_events_bridge._active_bridge", None
    )
    with pytest.raises(StopChannelOffError):
        await _stop()
    assert redis.hashes == {}
    assert audit[0]["details"]["outcome"] == "StopChannelOffError"


# -- Redis -------------------------------------------------------------------


async def test_a_change_redis_refuses_is_an_error(redis: _Redis) -> None:
    redis.down = True
    with pytest.raises(StopStoreError):
        await _stop()


@pytest.mark.parametrize("fail_closed", [False, True])
async def test_an_unreadable_redis_stops_runs_only_when_asked_to(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis, fail_closed: bool
) -> None:
    errors: list[str] = []
    monkeypatch.setattr(
        run_stops.logger, "error", lambda event, **_: errors.append(event)
    )
    flags = StopFlags(redis, fail_closed=fail_closed)
    get_run_control().stops = flags
    assert await flags.refresh()
    budget = LoopBudget()
    budget.tick()

    redis.down = True
    assert await flags.refresh() is False
    budget.tick()  # one failed read is not an outage
    monkeypatch.setattr(run_stops, "STALE_AFTER_SECONDS", -1.0)
    if fail_closed:
        with pytest.raises(RunStoppedError):
            budget.tick()
    else:
        budget.tick()
    assert await flags.refresh() is False
    assert errors == ["run_stops_unreadable"]  # said once, not at every read


async def test_a_known_stop_outlives_redis(redis: _Redis, bridge: _Bridge) -> None:
    await _stop()
    redis.down = True
    assert await bridge.stops.refresh() is False
    assert bridge.stops.match("acme", ())


async def test_a_redis_that_lost_its_data_gets_the_stop_back(
    redis: _Redis, bridge: _Bridge
) -> None:
    """Empty is what a lifted stop and a restarted Redis look like alike."""
    await _stop(tenant_id="acme")
    redis.hashes.clear()
    assert await bridge.stops.refresh()
    assert bridge.stops.match("acme", ())
    assert len(redis.hashes[STOPS_KEY]) == 2

    redis.hashes.clear()
    [stop] = bridge.stops.all()
    await lift_stop(stop, principal="root")
    assert bridge.stops.match("acme", ()) is None


async def test_a_lift_made_elsewhere_is_not_undone(redis: _Redis) -> None:
    here, there = StopFlags(redis), StopFlags(redis)
    await here.change(RunStop())
    await there.refresh()
    await there.change(RunStop(), lift=True)
    assert await here.refresh()
    assert here.all() == []
