"""Reading messages after the answer: when, in what order, and until when."""

from __future__ import annotations

import asyncio
import time

import pytest

from baselith.core.config.overrides import override_config
from baselith.core.services.user_memory import background
from baselith.core.services.user_memory.background import (
    drain_learning,
    schedule_learning,
)
from tests.unit.core.services.user_memory.conftest import settings, signed_in


@pytest.fixture
def learned(service, monkeypatch):
    """Records what the service is asked to read; ``gate`` holds it back."""
    calls: list[tuple[str, str, str | None, float]] = []

    async def learn(user_id, message, *, conversation_id, said_at):
        if message.startswith("slow"):
            await asyncio.sleep(0.02)
        if message.startswith("boom"):
            raise ValueError("the model said: secret")
        calls.append((user_id, message, conversation_id, said_at))
        return 1

    monkeypatch.setattr(service, "learn", learn)
    return calls


async def test_a_message_is_read_with_its_author_and_time(learned) -> None:
    schedule_learning("I am a pilot", "c1", said_at=7.0)
    await drain_learning(1.0)
    assert learned == [("ann", "I am a pilot", "c1", 7.0)]
    before = time.time()
    schedule_learning("I am a pilot")
    await drain_learning(1.0)
    assert before <= learned[1][3] <= time.time()


async def test_nothing_starts_when_there_is_nobody_or_nothing(learned) -> None:
    with override_config(settings(USER_MEMORY_ENABLED=False)):
        schedule_learning("I am a pilot")
    schedule_learning("thanks")
    with signed_in("user-api", person=False):
        schedule_learning("I am a pilot")
    assert not background._tasks
    await drain_learning(1.0)
    assert learned == []


async def test_one_users_messages_are_read_in_order(learned) -> None:
    schedule_learning("slow first")
    schedule_learning("then second")
    with signed_in("bob"):
        schedule_learning("bob is quick")
    await drain_learning(1.0)
    assert [m for _, m, *_ in learned] == ["bob is quick", "slow first", "then second"]


async def test_a_failure_is_logged_by_class_and_stops_nobody(
    learned, monkeypatch
) -> None:
    warned: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        background.logger, "warning", lambda m, extra: warned.append((m, extra))
    )
    schedule_learning("boom goes it")
    schedule_learning("I am a pilot")
    await drain_learning(1.0)
    assert len(learned) == 1
    assert warned == [("user_memory_learning_failed", {"error": "ValueError"})]


async def test_the_backlog_is_bounded(learned, monkeypatch) -> None:
    monkeypatch.setattr(background, "MAX_BACKLOG", 2)
    for i in range(4):
        schedule_learning(f"slow {i}")
    await drain_learning(1.0)
    assert [m for _, m, *_ in learned] == ["slow 0", "slow 1"]


async def test_one_users_burst_leaves_room_for_everybody_else(
    learned, monkeypatch
) -> None:
    warned: list[dict] = []
    monkeypatch.setattr(
        background.logger, "warning", lambda m, extra: warned.append({m: extra})
    )
    cap = background.MAX_PENDING_PER_OWNER
    for i in range(background.MAX_BACKLOG + 44):
        schedule_learning(f"slow {i}")
        assert background._pending == {("acme", "ann"): min(i + 1, cap)}
    assert len(background._tasks) == cap
    dropped = {"reason": "owner", "backlog": cap}
    assert warned == [{"user_memory_backlog_full": dropped}] * (
        background.MAX_BACKLOG + 44 - cap
    )
    with signed_in("bob"):
        schedule_learning("bob is heard")
    assert background._pending == {("acme", "ann"): cap, ("acme", "bob"): 1}
    await drain_learning(2.0)
    assert sorted(m for _, m, *_ in learned) == [
        "bob is heard",
        *(f"slow {i}" for i in range(cap)),
    ]
    assert background._pending == {}
    schedule_learning("slow again")  # the user is read again once caught up
    await drain_learning(1.0)
    assert learned[-1][1] == "slow again"


async def test_another_tenants_namesake_is_another_owner(learned) -> None:
    from baselith.core.context import reset_tenant_context, set_tenant_context

    for i in range(background.MAX_PENDING_PER_OWNER + 1):
        schedule_learning(f"slow {i}")
    tenant = set_tenant_context("globex")
    try:
        schedule_learning("slow elsewhere")
        assert background._pending[("globex", "ann")] == 1
    finally:
        reset_tenant_context(tenant)
        await drain_learning(1.0)
    assert background._pending == {}


async def test_the_process_limit_names_itself(learned, monkeypatch) -> None:
    warned: list[dict] = []
    monkeypatch.setattr(
        background.logger, "warning", lambda m, extra: warned.append(extra)
    )
    monkeypatch.setattr(background, "MAX_BACKLOG", 1)
    schedule_learning("slow one")
    with signed_in("bob"):
        schedule_learning("slow two")
    await drain_learning(1.0)
    assert warned == [{"reason": "process", "backlog": 1}]
    assert background._pending == {}


async def test_nothing_stays_counted_when_reading_fails_or_is_cancelled(
    learned,
) -> None:
    schedule_learning("boom goes it")
    await drain_learning(1.0)
    assert background._pending == {}

    schedule_learning("slow one")  # cancelled while it is being read
    await asyncio.sleep(0)
    schedule_learning("slow two")  # cancelled waiting for the first
    await drain_learning(0.0)
    assert background._pending == {} and learned == []

    schedule_learning("slow three")  # cancelled before its first step
    (task,) = background._tasks
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)
    assert background._pending == {} and not background._tasks
    schedule_learning("I am a pilot")
    await drain_learning(1.0)
    assert [m for _, m, *_ in learned] == ["I am a pilot"]


async def test_draining_gives_up_after_its_limit(learned) -> None:
    schedule_learning("slow one")
    await drain_learning(0.0)
    assert learned == [] and not background._tasks
    await drain_learning(0.0)


def test_each_event_loop_gets_its_own_slots(learned) -> None:
    async def run() -> None:
        # More people than slots, so that somebody waits: only a semaphore with
        # a waiter belongs to a loop.
        for i in range(background._CONCURRENCY + 2):
            with signed_in(f"user{i}"):
                schedule_learning("slow one")
        await drain_learning(1.0)

    asyncio.run(run())
    asyncio.run(run())
    assert len(learned) == 2 * (background._CONCURRENCY + 2)


async def test_a_message_of_an_earlier_loop_gives_back_to_its_own_count(
    learned, monkeypatch
) -> None:
    schedule_learning("I am quick")
    (earlier_task,) = background._tasks
    earlier = background._pending
    monkeypatch.setattr(background, "_slots", None)  # as on another event loop
    for i in range(background.MAX_PENDING_PER_OWNER):
        schedule_learning(f"slow {i}")
    await earlier_task
    await asyncio.sleep(0)
    assert earlier == {}
    assert background._pending == {("acme", "ann"): background.MAX_PENDING_PER_OWNER}
    await drain_learning(1.0)
    assert background._pending == {}
