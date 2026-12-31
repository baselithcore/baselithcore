"""The rules around the store: switches, expiry, holds, the race with a deletion."""

from __future__ import annotations

import asyncio
import time

import pytest

from baselith.core.config.overrides import override_config
from baselith.core.privacy.holds import (
    DestructionHold,
    register_hold_source,
    unregister_hold_source,
)
from baselith.core.services.user_memory.service import (
    MemoryHeldError,
    UserMemoryService,
    get_user_memory_service,
    reset_user_memory_service,
)
from baselith.core.services.user_memory.store import InMemoryUserMemoryStore
from tests.unit.core.services.user_memory.conftest import fact, settings
from tests.unit.core.services.user_memory.store_contract import memory, texts

DAY = 86_400.0
PILOT = {"facts": [fact("The user is a pilot.", "I am a pilot")]}


@pytest.fixture
def hold():
    """Hold ``(tenant, user)`` pairs, or fail when asked to."""
    held: list[DestructionHold] = []
    broken: list[bool] = []

    async def source(query):
        if broken:
            raise RuntimeError("store down")
        return tuple(held)

    register_hold_source("test", source)

    def _hold(tenant: str = "acme", user: str = "ann", *, unreadable: bool = False):
        if unreadable:
            broken.append(True)
        else:
            held.append(DestructionHold("h", tenant, user, "test"))

    yield _hold
    unregister_hold_source("test")


async def test_a_message_teaches_and_the_next_answer_knows(service, model) -> None:
    model.answers = [PILOT]
    before = time.time()
    assert await service.learn("ann", "I am a pilot", conversation_id="c1") == 1
    (kept,) = await service.recall("ann")
    assert (kept.topic, kept.content) == ("work", "The user is a pilot.")
    assert kept.conversation_id == "c1" and before <= kept.updated_at <= time.time()
    assert await service.recall("bob") == []


async def test_no_model_is_called_unless_everybody_agreed(service, model) -> None:
    await service.set_paused("ann", True)
    assert await service.learn("ann", "I am a pilot") == 0
    await service.set_paused("ann", False)
    await service.set_tenant_enabled(False, by="admin")
    assert await service.learn("ann", "I am a pilot") == 0
    await service.set_tenant_enabled(True, by="admin")
    assert await service.learn("ann", "thanks") == 0
    assert model.prompts == []


async def test_a_pause_during_the_call_stops_the_save(service, model) -> None:
    answer = model.generate_response

    async def paused_meanwhile(prompt, **kwargs):
        await service.set_paused("ann", True)
        return await answer(prompt, **kwargs)

    model.answers, model.generate_response = [PILOT], paused_meanwhile
    assert await service.learn("ann", "I am a pilot") == 0
    assert await service.list_for("ann") == []


async def test_delete_all_wins_over_a_message_sent_before_it(service, model) -> None:
    sent = time.time()
    await service.clear("ann")
    model.answers = [PILOT, PILOT]
    assert await service.learn("ann", "I am a pilot", said_at=sent) == 0
    assert await service.learn("ann", "I am a pilot", said_at=time.time() + 1) == 1


async def test_a_message_older_than_a_deletions_record_is_not_read(
    service, model
) -> None:
    model.answers = [PILOT]
    now = time.time()
    assert await service.learn("ann", "I am a pilot", said_at=now - DAY - 1) == 0
    assert model.prompts == []
    assert await service.learn("ann", "I am a pilot", said_at=now - DAY + 60) == 1


async def test_correcting_and_forgetting(service, model) -> None:
    await service.store.save("ann", [memory("Lives in Rome."), memory("Is a cook.")])
    known = texts(await service.list_for("ann"))
    rome, cook = known.index("Lives in Rome.") + 1, known.index("Is a cook.") + 1
    model.answers = [
        {"facts": [fact("Lives in Oslo.", "I moved to Oslo", "identity", rome)]}
    ]
    assert await service.learn("ann", "I moved to Oslo") == 1
    assert set(texts(await service.list_for("ann"))) == {"Lives in Oslo.", "Is a cook."}
    cook = texts(await service.list_for("ann")).index("Is a cook.") + 1
    model.answers = [{"forget": [cook]}]
    assert await service.learn("ann", "Forget my job") == 0
    assert texts(await service.list_for("ann")) == ["Lives in Oslo."]


async def test_settings_bound_what_is_kept_and_told(service, model) -> None:
    now = time.time()
    await service.store.save(
        "ann", [memory(f"f{i}", at=now - 10 - i) for i in range(4)]
    )
    with override_config(
        settings(USER_MEMORY_MAX_PER_USER=3, USER_MEMORY_RECALL_LIMIT=2)
    ):
        assert texts(await service.recall("ann")) == ["f0", "f1"]
        model.answers = [PILOT]
        await service.learn("ann", "I am a pilot")
        assert texts(await service.list_for("ann")) == [
            "The user is a pilot.",
            "f0",
            "f1",
        ]


async def test_an_expired_memory_is_gone_before_the_sweep(service) -> None:
    now = time.time()
    await service.store.save(
        "ann", [memory("old", at=now - 11 * DAY), memory("new", at=now - 9 * DAY)]
    )
    with override_config(settings(USER_MEMORY_RETENTION_DAYS=10)):
        assert texts(await service.recall("ann")) == ["new"]
        (new,) = await service.list_for("ann")
        assert service.expires_at(new) == new.updated_at + 10 * DAY
        assert await service.purge_expired() == 1
    assert texts(await service.store.list_for("ann", since=0.0)) == ["new"]
    assert await service.purge_expired(5 * DAY) == 1


async def test_a_slow_model_is_given_up(service, model) -> None:
    async def forever(prompt, **kwargs):
        await asyncio.sleep(30)

    model.generate_response = forever
    with (
        override_config(settings(USER_MEMORY_TIMEOUT_SECONDS=0.01)),
        pytest.raises(TimeoutError),
    ):
        await service.learn("ann", "I am a pilot")


async def test_a_hold_stops_every_deletion_and_no_other(service, hold) -> None:
    old = memory("old", at=time.time() - 400 * DAY)
    await service.store.save("ann", [old])
    await service.store.save("bob", [memory("old", at=old.updated_at)])
    hold()
    with pytest.raises(MemoryHeldError):
        await service.clear("ann")
    with pytest.raises(MemoryHeldError):
        await service.delete("ann", old.id)
    assert await service.purge_expired() == 1
    assert texts(await service.store.list_for("ann", since=0.0)) == ["old"]
    assert await service.clear("bob") == 0


async def test_under_a_hold_learning_adds_and_removes_nothing(
    service, model, hold
) -> None:
    await service.store.save("ann", [memory("Lives in Rome.")])
    hold()
    model.answers = [
        {"facts": [fact("Lives in Oslo.", "I moved to Oslo", "identity", 1)]}
    ]
    with override_config(settings(USER_MEMORY_MAX_PER_USER=1)):
        assert await service.learn("ann", "I moved to Oslo") == 1
    assert len(await service.list_for("ann")) == 2


async def test_holds_that_cannot_be_read_stop_the_sweep(service, hold) -> None:
    await service.store.save("ann", [memory("old", at=1.0)])
    hold(unreadable=True)
    with pytest.raises(RuntimeError, match="nothing purged"):
        await service.purge_expired()
    with pytest.raises(MemoryHeldError):
        await service.clear("ann")
    assert len(await service.store.list_for("ann", since=0.0)) == 1


def test_one_service_per_process() -> None:
    reset_user_memory_service()
    try:
        with override_config(settings()):
            made = get_user_memory_service()
            assert get_user_memory_service() is made
            assert isinstance(made, UserMemoryService)
            assert isinstance(made.store, InMemoryUserMemoryStore)
    finally:
        reset_user_memory_service()
