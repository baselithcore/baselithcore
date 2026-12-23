"""The in-memory store against the shared contract, and the backend choice."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from baselith.core.services.user_memory.store import (
    InMemoryUserMemoryStore,
    build_store,
    content_key,
)
from baselith.core.services.user_memory.store_postgres import PostgresUserMemoryStore
from tests.unit.core.services.user_memory.store_contract import (
    UserMemoryStoreContract,
    bound_tenant,  # noqa: F401
)


class TestInMemoryStore(UserMemoryStoreContract):
    @pytest.fixture
    def store(self):
        return InMemoryUserMemoryStore()

    @pytest.fixture
    async def acme(self, bound_tenant, store):  # noqa: F811
        await store.set_tenant_enabled(True, by="admin")
        return bound_tenant


@pytest.mark.parametrize(
    ("backend", "postgres", "kind"),
    [
        ("auto", True, PostgresUserMemoryStore),
        ("auto", False, InMemoryUserMemoryStore),
        ("memory", True, InMemoryUserMemoryStore),
        ("postgres", False, PostgresUserMemoryStore),
    ],
)
def test_the_backend_follows_the_setting(monkeypatch, backend, postgres, kind):
    monkeypatch.setattr(
        "baselith.core.config.storage.get_storage_config",
        lambda: SimpleNamespace(postgres_enabled=postgres),
    )
    assert type(build_store(backend)) is kind


def test_one_key_per_fact_however_it_is_typed():
    assert content_key("Lives in Forlì.") == content_key(" lives  in FORLI ")
    assert content_key("Lives in Rome") != content_key("Lives in Milan")


async def test_an_empty_user_cannot_flip_the_tenants_switch():
    with pytest.raises(ValueError, match="empty user id"):
        await PostgresUserMemoryStore().set_paused("", True)
