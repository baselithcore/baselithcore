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
