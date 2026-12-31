"""Data-subject requests and the retention sweep reach the memories."""

from __future__ import annotations

import time

import pytest

from baselith.core.api import _regulatory_startup as startup
from baselith.core.config.overrides import override_config
from baselith.core.config.privacy import PrivacyConfig
from baselith.core.privacy import get_data_subject_service
from baselith.core.privacy.provider import (
    DataProvider,
    RestrictionProvider,
    RetentionProvider,
)
from baselith.core.services.user_memory.provider import UserMemoryDataProvider
from tests.unit.core.services.user_memory.conftest import settings
from tests.unit.core.services.user_memory.store_contract import memory, texts

DAY = 86_400.0


async def test_access_restriction_and_erasure(service) -> None:
    provider = UserMemoryDataProvider()
    assert isinstance(provider, DataProvider)
    assert isinstance(provider, RestrictionProvider)
    assert isinstance(provider, RetentionProvider)
    expired = memory("old", at=time.time() - 400 * DAY)
    fresh = memory("new")
    await service.store.save("ann", [expired, fresh])
    await service.store.save("bob", [memory("his")])

    assert await provider.restrict("ann", True) == 2
    assert await service.recall("ann") == []
    data = await provider.export("ann")
    assert (data["paused"], data["restricted"]) == (False, True)
    assert [m["content"] for m in data["memories"]] == ["new", "old"]
    assert data["memories"][0] == {
        "id": fresh.id,
        "topic": "work",
        "content": "new",
        "created_at": fresh.created_at,
        "updated_at": fresh.updated_at,
        "expires_at": service.expires_at(fresh),
        "conversation_id": "conv",
    }
    assert await provider.purge_expired(int(200 * DAY)) == 1
    assert await provider.erase("ann") == 1
    assert (await service.status("ann")).active
    assert texts(await service.list_for("bob")) == ["his"]


async def test_an_erasure_leaves_a_record_only_where_the_sweep_clears_it(
    service, monkeypatch
) -> None:
    seen: list[bool] = []

    async def erase(user_id: str, *, cutoff: bool) -> int:
        seen.append(cutoff)
        return 0

    monkeypatch.setattr(service.store, "erase", erase)
    for on in (True, False):
        with override_config(settings(USER_MEMORY_ENABLED=on)):
            await UserMemoryDataProvider(service).erase("ann")
    assert seen == [True, False]


async def test_a_given_service_is_the_one_used(service) -> None:
    assert UserMemoryDataProvider(service).service is service


@pytest.fixture
def registry():
    found = get_data_subject_service().registry
    found.unregister("user_memories")
    yield found
    found.unregister("user_memories")


@pytest.mark.parametrize(
    ("privacy", "feature", "postgres", "registered"),
    [
        (True, True, False, True),
        # Rows outlive the flag on Postgres, and a request must still find them.
        (True, False, True, True),
        (True, False, False, False),
        (False, True, True, False),
    ],
)
def test_when_the_provider_is_registered(
    registry, monkeypatch, privacy, feature, postgres, registered
) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(
        "baselith.core.config.storage.get_storage_config",
        lambda: SimpleNamespace(postgres_enabled=postgres),
    )
    with override_config(
        PrivacyConfig(enabled=privacy), settings(USER_MEMORY_ENABLED=feature)
    ):
        startup.register_user_memory_provider()
    assert (registry.get("user_memories") is not None) is registered


def test_startup_registers_it(monkeypatch) -> None:
    from fastapi import FastAPI

    called: list[str] = []
    for name in (
        "check_compliance_profile",
        "register_consent_provider",
        "register_memory_provider",
        "register_user_memory_provider",
    ):
        monkeypatch.setattr(startup, name, lambda *a, _n=name: called.append(_n))
    with override_config(PrivacyConfig(enabled=False)):
        startup.start_regulatory_subsystems(FastAPI())
    assert "register_user_memory_provider" in called


async def test_the_sweep_runs_with_the_feature_and_only_then(service) -> None:
    from baselith.core.privacy.runtime_retention import sweep_runtime_retention

    await service.store.save("ann", [memory("old", at=time.time() - 20 * DAY)])
    with override_config(settings(USER_MEMORY_ENABLED=False)):
        assert "user_memories" not in (await sweep_runtime_retention()).purged
    with override_config(settings(USER_MEMORY_RETENTION_DAYS=10)):
        assert (await sweep_runtime_retention()).purged["user_memories"] == 1


def test_the_feature_alone_starts_the_scheduler(monkeypatch) -> None:
    from types import SimpleNamespace

    started: list[tuple[int, bool]] = []

    class _Scheduler:
        def __init__(self, seconds: int, *, runtime: bool = False) -> None:
            started.append((seconds, runtime))

        def start(self) -> None:
            pass

    monkeypatch.setattr(
        "baselith.core.privacy.scheduler.RetentionScheduler", _Scheduler
    )
    for on in (False, True):
        app = SimpleNamespace(state=SimpleNamespace())
        with override_config(
            PrivacyConfig(enabled=False), settings(USER_MEMORY_ENABLED=on)
        ):
            startup.start_retention_scheduler(app)
    assert started == [(0, True)]
