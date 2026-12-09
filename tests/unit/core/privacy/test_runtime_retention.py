"""Runtime retention: opt-in horizons, terminal rows only, one failure never stops the rest.

The stores are faked (the suite mocks psycopg). What a statement does to real
rows is proven in ``tests/integration/test_runtime_retention_sql.py``; here the
tests pin the SQL text that makes the guarantee (terminal statuses named
positively, the live ones absent) and the control flow around it.
"""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.config.retention import RetentionConfig
from baselith.core.orchestration.checkpoint_postgres_sql import _PURGE_TERMINAL
from baselith.core.privacy import runtime_retention as retention
from baselith.core.privacy.runtime_retention import (
    sweep_runtime_retention,
    unbounded_tables,
    warn_unbounded_growth,
)
from baselith.core.privacy.scheduler import RetentionScheduler

DEFAULTS = RetentionConfig()


def _config(**days: int) -> RetentionConfig:
    return RetentionConfig(
        **{f"RETENTION_{k.upper()}_DAYS": v for k, v in days.items()}
    )


class _Store:
    """Records the purge it is asked for."""

    def __init__(self, removed: int = 0, raises: bool = False) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.removed = removed
        self.raises = raises

    def _record(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> int:
        self.calls.append((name, args, kwargs))
        if self.raises:
            raise RuntimeError("database is down")
        return self.removed

    async def purge_terminal(self, *args: Any, **kwargs: Any) -> int:
        return self._record("purge_terminal", args, kwargs)

    async def purge_completed_before(self, *args: Any, **kwargs: Any) -> int:
        return self._record("purge_completed_before", args, kwargs)

    async def purge_deliveries_before(self, *args: Any, **kwargs: Any) -> int:
        return self._record("purge_deliveries_before", args, kwargs)

    async def purge_dead(self, *args: Any, **kwargs: Any) -> int:
        return self._record("purge_dead", args, kwargs)


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    made = SimpleNamespace(
        checkpoints=_Store(3),
        ledger=_Store(5),
        webhooks=_Store(7),
        a2a=_Store(11),
        outbox=_Store(13),
    )
    monkeypatch.setattr(retention, "_checkpoint_store", lambda: made.checkpoints)
    monkeypatch.setattr(retention, "_tool_ledger", lambda: made.ledger)
    monkeypatch.setattr(retention, "_webhook_store", lambda: made.webhooks)
    monkeypatch.setattr(retention, "_a2a_store", lambda: made.a2a)
    monkeypatch.setattr(retention, "_outbox", lambda: made.outbox)
    return made


# --------------------------------------------------------------------------- #
# Defaults: nothing is deleted unless asked
# --------------------------------------------------------------------------- #


def test_every_horizon_is_off_by_default() -> None:
    assert DEFAULTS.horizons == dict.fromkeys(DEFAULTS.horizons, 0)
    assert not DEFAULTS.enabled


async def test_nothing_runs_with_the_defaults(stores: SimpleNamespace) -> None:
    report = await sweep_runtime_retention(DEFAULTS)

    assert report.purged == {} and report.complete
    assert all(not s.calls for s in vars(stores).values())


async def test_each_horizon_drives_only_its_own_store(stores: SimpleNamespace) -> None:
    report = await sweep_runtime_retention(_config(checkpoint=30, a2a_task=7))

    assert report.purged == {"checkpoints": 3, "a2a_tasks": 11}
    assert stores.checkpoints.calls == [("purge_terminal", (30 * 86400.0,), {})]
    assert stores.a2a.calls == [("purge_terminal", (7 * 86400.0,), {})]
    assert not stores.ledger.calls and not stores.webhooks.calls
    assert not stores.outbox.calls


async def test_webhook_deliveries_keep_unfinished_ones(stores: SimpleNamespace) -> None:
    await sweep_runtime_retention(_config(webhook_delivery=10))

    (name, args, kwargs), *_ = stores.webhooks.calls
    assert name == "purge_deliveries_before"
    assert kwargs == {"finished_only": True}
    assert args[0] < __import__("time").time()


# --------------------------------------------------------------------------- #
# Failure isolation and unsupported backends
# --------------------------------------------------------------------------- #


async def test_one_failing_table_does_not_stop_the_others(
    stores: SimpleNamespace,
) -> None:
    stores.checkpoints.raises = True

    report = await sweep_runtime_retention(
        _config(checkpoint=1, tool_ledger=1, a2a_task=1)
    )

    assert report.failed == {"checkpoints": "RuntimeError"}
    assert report.purged == {"tool_ledger": 5, "a2a_tasks": 11}
    assert not report.complete


async def test_a_backend_that_cannot_purge_is_skipped_not_failed(
    stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retention, "_checkpoint_store", lambda: object())
    monkeypatch.setattr(retention, "_webhook_store", lambda: None)

    report = await sweep_runtime_retention(_config(checkpoint=1, webhook_delivery=1))

    assert report.skipped.keys() == {"checkpoints", "webhook_deliveries"}
    assert report.complete and report.purged == {}


# --------------------------------------------------------------------------- #
# The guarantee: terminal rows only
# --------------------------------------------------------------------------- #


def test_the_checkpoint_purge_names_terminal_statuses_and_no_live_one() -> None:
    sql = " ".join(_PURGE_TERMINAL.split())
    selecting = sql.split("), snapshots AS")[0]
    assert "status IN ('completed', 'failed')" in selecting
    for live in ("running", "awaiting_approval"):
        assert live not in sql, f"{live!r} must never appear in a purge"
    # The terminal test is repeated on the outer delete, and a live lease protects.
    assert sql.endswith("AND status IN ('completed', 'failed')")
    assert "lease_expires_at IS NULL OR lease_expires_at <" in sql
    assert "FOR UPDATE SKIP LOCKED" in sql
    # Snapshots go in the same statement as their run.
    assert "DELETE FROM agent_checkpoint_history" in sql


def test_every_runtime_purge_statement_selects_by_a_positive_terminal_list() -> None:
    from baselith.core.a2a.task_store_postgres import _PURGE_TERMINAL as A2A
    from baselith.core.orchestration.idempotency_postgres import _PURGE as LEDGER
    from baselith.core.webhooks.outbox_postgres import _PURGE_DEAD
    from baselith.core.webhooks.store_postgres import _PURGE_FINISHED_DELIVERIES

    assert "status IN ('completed', 'canceled', 'failed', 'rejected')" in A2A
    for live in ("submitted", "working", "input-required", "auth-required"):
        assert live not in A2A
    assert "status = 'completed'" in LEDGER
    assert "status = 'dead'" in _PURGE_DEAD
    assert "status IN ('success', 'failed')" in _PURGE_FINISHED_DELIVERIES
    for statement in (A2A, LEDGER, _PURGE_DEAD, _PURGE_TERMINAL):
        # Every one is a bounded batch: the size is the last bind.
        assert re.search(r"LIMIT %s\s*(\)|FOR UPDATE SKIP LOCKED)", statement)


# --------------------------------------------------------------------------- #
# The boot warning
# --------------------------------------------------------------------------- #


def test_the_boot_warning_names_the_tables_that_grow_without_a_bound(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(retention, "_in_use", lambda name: True)

    tables = warn_unbounded_growth(_config(checkpoint=30))

    assert "agent_checkpoints" not in tables  # bounded: not named
    assert {
        "tool_invocations",
        "webhook_deliveries",
        "a2a_tasks",
        "webhook_outbox",
    } <= set(tables)


def test_the_warning_is_silent_when_every_table_in_use_has_a_horizon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(retention, "_in_use", lambda name: True)
    full = _config(
        checkpoint=1, tool_ledger=1, webhook_delivery=1, a2a_task=1, webhook_outbox=1
    )

    assert warn_unbounded_growth(full) == []
    assert unbounded_tables(full) == {}


def test_a_subsystem_the_deployment_does_not_run_is_not_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(retention, "_in_use", lambda name: name == "a2a_tasks")

    assert warn_unbounded_growth(DEFAULTS) == ["a2a_tasks"]


# --------------------------------------------------------------------------- #
# The scheduler
# --------------------------------------------------------------------------- #


async def test_the_scheduler_runs_the_runtime_sweep_without_a_privacy_horizon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran = asyncio.Event()

    async def _sweep() -> None:
        ran.set()

    monkeypatch.setattr(
        "baselith.core.privacy.runtime_retention.sweep_runtime_retention", _sweep
    )
    monkeypatch.setattr(
        "baselith.core.privacy.scheduler.get_data_subject_service",
        lambda: pytest.fail("the privacy sweep must not run with a zero horizon"),
    )

    scheduler = RetentionScheduler(0, 3600, runtime=True)
    scheduler.start()
    await asyncio.wait_for(ran.wait(), timeout=1.0)
    await scheduler.stop()


async def test_a_runtime_sweep_that_raises_never_kills_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    twice = asyncio.Event()

    async def _sweep() -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            twice.set()
        raise RuntimeError("boom")

    monkeypatch.setattr(
        "baselith.core.privacy.runtime_retention.sweep_runtime_retention", _sweep
    )
    scheduler = RetentionScheduler(0, 0, runtime=True)  # no wait between cycles
    scheduler.start()
    await asyncio.wait_for(twice.wait(), timeout=1.0)
    await scheduler.stop()


def test_the_scheduler_starts_for_runtime_retention_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from baselith.core.api import _regulatory_startup as startup
    from baselith.core.config import privacy as privacy_config
    from baselith.core.config import retention as retention_config

    started: list[tuple[int, bool]] = []

    class _Scheduler:
        def __init__(self, seconds: int, *, runtime: bool = False) -> None:
            started.append((seconds, runtime))

        def start(self) -> None:
            pass

    monkeypatch.setattr(
        privacy_config,
        "get_privacy_config",
        lambda: SimpleNamespace(enabled=False, retention_days=0),
    )
    monkeypatch.setattr(retention, "warn_unbounded_growth", lambda config=None: [])
    monkeypatch.setattr(
        "baselith.core.privacy.scheduler.RetentionScheduler", _Scheduler
    )
    app = SimpleNamespace(state=SimpleNamespace())

    monkeypatch.setattr(
        retention_config, "get_retention_config", lambda: _config(a2a_task=3)
    )
    startup.start_retention_scheduler(app)
    assert started == [(0, True)] and app.state.retention_scheduler is not None

    started.clear()
    monkeypatch.setattr(retention_config, "get_retention_config", lambda: DEFAULTS)
    startup.start_retention_scheduler(app)
    assert started == [] and app.state.retention_scheduler is None
