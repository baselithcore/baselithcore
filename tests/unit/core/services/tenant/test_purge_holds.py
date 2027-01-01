"""A tenant purge stops before its first delete while anything is held."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest

from baselith.core.privacy import (
    DestructionHold,
    HoldQuery,
    register_hold_source,
    unregister_hold_source,
)
from baselith.core.services.tenant import (
    TenantPurgeBlockedError,
    TenantPurgeHeldError,
    purge_stores,
    purge_tenant_data,
)
from baselith.core.services.tenant import purge as purge_module

pytestmark = [pytest.mark.unit]

Register = Callable[[Any], None]


@pytest.fixture
def holds() -> Iterator[Register]:
    def _register(answer: Any) -> None:
        async def _source(query: HoldQuery) -> Any:
            if isinstance(answer, Exception):
                raise answer
            return answer

        register_hold_source("test", _source)

    yield _register
    unregister_hold_source("test")


@pytest.fixture
def deleted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the purge deleted: one table and the stores, both faked."""
    done: list[str] = []

    async def _tables() -> list[str]:
        return ["interactions"]

    async def _delete(statement: str, *args: Any, **kwargs: Any) -> int:
        done.append("table")
        return 0

    async def _stores(tenant_id: str) -> Any:
        done.append("stores")
        return purge_stores.TenantStoresPurge()

    monkeypatch.setattr(purge_module, "tenant_scoped_tables", _tables)
    monkeypatch.setattr(purge_module, "delete_in_batches", _delete)
    monkeypatch.setattr(purge_module, "_rls_enabled", lambda: False)
    monkeypatch.setattr(purge_module, "_unreachable_stores", dict)
    monkeypatch.setattr(purge_stores, "purge_tenant_stores", _stores)
    return done


async def test_a_hold_stops_the_purge_and_is_named(
    holds: Register, deleted: list[str]
) -> None:
    holds([DestructionHold("h-1", "uni-a", "anna")])

    with pytest.raises(TenantPurgeHeldError, match="nothing was deleted.*h-1") as hit:
        await purge_tenant_data("uni-a")

    assert deleted == []
    assert hit.value.hold_ids == ("h-1",)
    assert hit.value.purged == {}
    assert hit.value.pending == ["interactions", "vectorstore"]
    # A caller that already handles a blocked purge handles this one.
    assert isinstance(hit.value, TenantPurgeBlockedError)
    assert "anna" not in str(hit.value)


async def test_holds_that_cannot_be_read_stop_the_purge(
    holds: Register, deleted: list[str]
) -> None:
    holds(ConnectionError("the register is down"))

    with pytest.raises(TenantPurgeHeldError, match="could not be read"):
        await purge_tenant_data("uni-a")

    assert deleted == []


async def test_the_hold_of_another_tenant_does_not_stop_it(
    holds: Register, deleted: list[str]
) -> None:
    holds([DestructionHold("h-1", "uni-b", "anna")])

    assert await purge_tenant_data("uni-a") == {"interactions": 0}
    assert deleted == ["table", "stores"]
