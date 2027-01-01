"""A retention sweep asks what is held before it deletes, and deletes nothing blind.

Which rows a hold keeps is shown on a real database in
``tests/integration/test_retention_holds_postgres.py``. Here: what the sweeps hand
to the stores, and what they do when the holds cannot be read.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from baselith.core.config.retention import RetentionConfig
from baselith.core.evaluation.online_store import (
    InMemoryOnlineEvalStore,
    OnlineEvalRecord,
    purge_expired,
)
from baselith.core.privacy import (
    DataProviderRegistry,
    DataSubjectService,
    DestructionHold,
    HoldQuery,
    HoldsUnavailableError,
    PostgresDataProvider,
    held_keys,
    register_hold_source,
    registered_hold_sources,
    run_state,
    runtime_retention,
    unregister_hold_source,
)

pytestmark = [pytest.mark.unit]

KEYS = ["uni-a\x1f", "uni-a\x1fanna"]
ALL_ON = RetentionConfig(
    RETENTION_CHECKPOINT_DAYS=1,
    RETENTION_TOOL_LEDGER_DAYS=1,
    RETENTION_WEBHOOK_DELIVERY_DAYS=1,
    RETENTION_A2A_TASK_DAYS=1,
    RETENTION_WEBHOOK_OUTBOX_DAYS=1,
)


@pytest.fixture(autouse=True)
def _no_sources() -> Iterator[None]:
    for name in registered_hold_sources():
        unregister_hold_source(name)
    yield
    for name in registered_hold_sources():
        unregister_hold_source(name)


@pytest.fixture
def hold() -> None:
    async def _source(query: HoldQuery) -> list[DestructionHold]:
        return [
            DestructionHold("h-1", "uni-a", "anna"),
            DestructionHold("h-2", "uni-a", "anna"),
        ]

    register_hold_source("test", _source)


@pytest.fixture
def unreadable_holds() -> None:
    async def _source(query: HoldQuery) -> list[DestructionHold]:
        raise ConnectionError("the register is down")

    register_hold_source("test", _source)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """One fake behind every runtime table."""
    fake = SimpleNamespace(
        purge_terminal=AsyncMock(return_value=1),
        purge_completed_before=AsyncMock(return_value=1),
        purge_deliveries_before=AsyncMock(return_value=1),
        purge_dead=AsyncMock(return_value=1),
    )
    for name in (
        "_checkpoint_store",
        "_tool_ledger",
        "_webhook_store",
        "_a2a_store",
        "_outbox",
    ):
        monkeypatch.setattr(runtime_retention, name, lambda: fake)
    monkeypatch.setattr(runtime_retention, "_user_memory_days", lambda: 0)
    monkeypatch.setattr(run_state, "_checkpoint_store", lambda: fake)
    monkeypatch.setattr(run_state, "_ledger_in_use", lambda: True)
    monkeypatch.setattr(
        "baselith.core.orchestration.ledger_factory.get_tool_ledger", lambda: fake
    )
    return fake


def _calls(store: SimpleNamespace) -> list[Any]:
    return [call for method in vars(store).values() for call in method.await_args_list]


async def test_a_hold_gives_the_key_of_its_person_and_of_its_tenants_unnamed_rows(
    hold: None,
) -> None:
    assert await held_keys() == KEYS


async def test_nothing_is_held_without_a_source() -> None:
    assert await held_keys() == []


async def test_every_runtime_store_is_told_what_is_held(
    store: SimpleNamespace, hold: None
) -> None:
    report = await runtime_retention.sweep_runtime_retention(ALL_ON)

    assert report.complete and len(report.purged) == 5
    assert [call.kwargs["held"] for call in _calls(store)] == [KEYS] * 5


async def test_unreadable_holds_fail_every_runtime_table(
    store: SimpleNamespace, unreadable_holds: None
) -> None:
    report = await runtime_retention.sweep_runtime_retention(ALL_ON)

    assert set(report.failed.values()) == {"HoldsUnavailableError"}
    assert len(report.failed) == 5 and not report.purged
    assert _calls(store) == []


async def test_a_store_that_cannot_leave_rows_out_fails_instead_of_deleting(
    store: SimpleNamespace, hold: None
) -> None:
    deleted = []

    async def _old_signature(seconds: float) -> int:
        deleted.append(seconds)
        return 1

    store.purge_terminal = _old_signature

    report = await runtime_retention.sweep_runtime_retention(ALL_ON)

    assert report.failed == {"checkpoints": "TypeError", "a2a_tasks": "TypeError"}
    assert deleted == []


async def test_the_ledger_is_purged_before_the_runs_that_name_its_owner(
    store: SimpleNamespace, hold: None
) -> None:
    order: list[str] = []
    store.purge_terminal.side_effect = lambda *a, **k: order.append("runs") or 1
    store.purge_completed_before.side_effect = lambda *a, **k: (
        order.append("ledger") or 1
    )

    assert await run_state.RunStateDataProvider().purge_expired(60) == 2
    assert order == ["ledger", "runs"]
    assert [call.kwargs for call in _calls(store)] == [{"held": KEYS}] * 2

    order.clear()
    await runtime_retention.sweep_runtime_retention(
        RetentionConfig(RETENTION_CHECKPOINT_DAYS=1, RETENTION_TOOL_LEDGER_DAYS=1)
    )
    assert order == ["ledger", "runs"]


async def test_the_privacy_sweep_reports_unreadable_holds_and_deletes_nothing(
    store: SimpleNamespace, unreadable_holds: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_database(*_a: Any, **_k: Any) -> Any:
        pytest.fail("a delete was issued")

    monkeypatch.setattr("baselith.core.privacy.postgres.get_async_cursor", _no_database)
    registry = DataProviderRegistry()
    registry.register(PostgresDataProvider())
    registry.register(run_state.RunStateDataProvider())

    report = await DataSubjectService(registry).purge_expired(60)

    assert set(report.failed) == {"postgres", "run_state"}
    assert not any(report.purged.values())
    assert _calls(store) == []


def _evaluations() -> InMemoryOnlineEvalStore:
    store = InMemoryOnlineEvalStore()
    for tenant in ("uni-a", "uni-b"):
        store._records.append(
            OnlineEvalRecord(
                intent="qa",
                source="checks",
                score=1.0,
                quality="good",
                tenant_id=tenant,
                created_at=1.0,
            )
        )
    return store


async def test_online_evaluations_of_a_tenant_with_a_hold_are_kept(hold: None) -> None:
    store = _evaluations()

    assert await purge_expired(store, 30) == 1
    assert [r.tenant_id for r in await store.recent()] == ["uni-a"]


async def test_online_evaluations_are_kept_while_holds_cannot_be_read(
    unreadable_holds: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    failures: list[str] = []
    monkeypatch.setattr(
        "baselith.core.evaluation.online_store.record_failure", failures.append
    )
    store = _evaluations()

    assert await purge_expired(store, 30) == 0
    assert len(store) == 2 and failures == ["retention"]


async def test_the_error_says_nothing_was_purged(unreadable_holds: None) -> None:
    with pytest.raises(HoldsUnavailableError, match="nothing purged"):
        await held_keys()
