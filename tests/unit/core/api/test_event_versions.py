"""Events written by another release: what is passed on and what is refused."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from pydantic import ValidationError

from baselith.core.api.events import (
    EVENT_SCHEMA_VERSION,
    MAX_FORWARDED_EVENT_BYTES,
    AgentEvent,
    EventType,
    ForwardedEvent,
    decode_event,
)
from baselith.core.orchestration.run_event_log import RunEventLog
from baselith.core.orchestration.run_events import (
    TERMINAL_EVENT_TYPES,
    get_run_event_stream,
    reset_run_event_stream,
    set_run_event_broadcaster,
)
from baselith.core.orchestration.run_events_bridge import (
    RUN_EVENTS_CHANNEL_PREFIX,
    RedisRunEventsBridge,
)
from baselith.plugins.api_routers.routes._run_http import event_frame, public_event
from tests.unit.core.orchestration._fake_run_redis import FakeRunRedis

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _clean():
    reset_run_event_stream()
    set_run_event_broadcaster(None)
    yield
    set_run_event_broadcaster(None)
    reset_run_event_stream()


def _wire(**fields: Any) -> str:
    return json.dumps(
        {
            "type": "plan_updated",
            "id": "e1",
            "content": "text",
            "data": {"run_id": "r", "x": 1},
            "timestamp": "2027-01-01T00:00:00+00:00",
            "schema_version": 2,
            **fields,
        }
    )


def test_an_event_says_its_version_and_one_without_it_is_the_first() -> None:
    event = AgentEvent(type=EventType.THOUGHT)
    assert event.to_dict()["schema_version"] == EVENT_SCHEMA_VERSION == 1
    assert decode_event('{"type": "thought"}').schema_version == 1


def test_an_unknown_type_is_passed_on_whole() -> None:
    wire = _wire(added_later=True)
    event = decode_event(wire)
    assert isinstance(event, ForwardedEvent)
    assert json.loads(event.model_dump_json()).items() >= json.loads(wire).items()
    frame = event_frame(event)
    assert frame.startswith("id: e1\nevent: plan_updated\ndata: {")


@pytest.mark.parametrize("name", ["plan_updated", "final_answer", "errors", "humans"])
def test_an_unknown_type_never_ends_a_stream(name) -> None:
    assert decode_event(_wire(type=name)).type not in TERMINAL_EVENT_TYPES


@pytest.mark.parametrize(
    "fields",
    [
        {"data": "not an object"},
        {"content": {"a": 1}},
        {"schema_version": 0},
        {"schema_version": "two"},
        {"type": ""},
        {"type": 7},
        {"type": None},
        {"type": "FINAL"},
        {"type": "x\n\nevent: final\ndata: {}"},
        {"type": "plan\n"},
        {"type": "x" * 65},
        {"id": "e1\nevent: final"},
        {"id": ""},
        {"id": "x" * 129},
        {"data": {"blob": "x" * MAX_FORWARDED_EVENT_BYTES}},
    ],
)
def test_a_malformed_or_oversized_unknown_event_is_refused(fields) -> None:
    with pytest.raises(ValueError):
        decode_event(_wire(**fields))


@pytest.mark.parametrize("wire", ["", "{", "[]", "{}", '{"data": {}}'])
def test_what_is_not_an_event_is_refused(wire) -> None:
    with pytest.raises(ValidationError):
        decode_event(wire)


def test_a_known_type_is_validated_as_before_whatever_its_version() -> None:
    for broken in ({"data": "text"}, {"content": 5}, {"schema_version": -1}):
        with pytest.raises(ValidationError) as refusal:
            decode_event(_wire(**{"type": "tool_call", **broken}))
        # Refused as the event it says it is, not tried as an unknown one.
        assert refusal.value.title == "AgentEvent"
    event = decode_event(_wire(type="tool_call"))
    assert type(event) is AgentEvent
    assert event.type is EventType.TOOL_CALL
    assert event.schema_version == 2


def test_only_the_wire_may_bring_an_unknown_type() -> None:
    with pytest.raises(ValidationError):
        AgentEvent(type="plan_updated")  # type: ignore[arg-type]


def test_the_user_who_owns_the_run_gets_the_envelope_only() -> None:
    event = decode_event(
        _wire(secret="S", agent_id="S", data={"run_id": "r", "error": "S"}, content="S")
    )
    shown = public_event(event)
    assert "S" not in shown.model_dump_json()
    assert (shown.type, shown.id, shown.timestamp, shown.schema_version) == (
        event.type,
        event.id,
        event.timestamp,
        2,
    )
    assert shown.data == {"run_id": "r"}


async def test_the_bridge_passes_it_on_in_order_and_refuses_the_malformed() -> None:
    redis = FakeRunRedis()
    bridge = RedisRunEventsBridge(redis, redis)
    await bridge.start()
    try:
        async with get_run_event_stream().subscribe("r") as feed:
            for wire in (
                _wire(type="run_started", id="1"),
                _wire(id="2"),
                _wire(id="bad", data=[]),
                _wire(type="tool_call", id="3"),
            ):
                await redis.publish(f"{RUN_EVENTS_CHANNEL_PREFIX}r", wire)
            got = [await asyncio.wait_for(feed.__anext__(), 2) for _ in range(3)]
    finally:
        await bridge.stop()
    assert [event.id for event in got] == ["1", "2", "3"]
    assert got[1].type.value == "plan_updated"


async def test_the_log_gives_it_back_too() -> None:
    redis = FakeRunRedis()
    for wire in (_wire(id="1"), _wire(id="bad", data=[]), _wire(type="thought")):
        await redis.xadd("run:events:r", {"event": wire})
    entries = await RunEventLog(redis, 60).read("r")
    assert [entry.event.type.value for entry in entries] == ["plan_updated", "thought"]
