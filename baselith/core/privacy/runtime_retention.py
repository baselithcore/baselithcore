"""Retention sweep for runtime state, and the boot warning when it is off.

Durable runs and their snapshots, the tool-call ledger, webhook deliveries and
outbox entries, and A2A tasks are written by the runtime and never deleted by
it: a finished row stays until somebody removes it, so a long-lived deployment's
database grows without bound. ``RETENTION_*_DAYS`` bounds each table
(:mod:`baselith.core.config.retention`); this module is the sweep that applies
them, run by the existing retention scheduler
(:class:`baselith.core.privacy.scheduler.RetentionScheduler`) once a day.

**Opt-in.** Every horizon defaults to ``0`` (keep forever, the behaviour before
this existed). :func:`warn_unbounded_growth` says so at boot, naming the tables
of the subsystems the deployment actually runs, so the growth is a decision
rather than a surprise.

**Terminal rows only.** Each store's purge names its terminal states
positively, so a run ``running`` or ``awaiting_approval``, an A2A task a worker
or a client is waiting on, a pending webhook delivery or outbox entry, and an
``in_flight`` or ``failed`` ledger row can never match, however old.

**Destruction holds.** None of these tables has a column for the person. A run
records who started it, and a ledger row is tied to its run, so those of a person
under hold are left out. An A2A task, a webhook delivery and an outbox entry name
nobody: while their tenant has any hold, they wait. Holds that cannot be read fail
every step, with nothing deleted.

**Memories learned from conversations** are swept here too, on their own setting
(``USER_MEMORY_RETENTION_DAYS``), which has no "keep forever".

**One failure does not stop the sweep.** A store that raises is recorded under
:attr:`RuntimeRetentionReport.failed`, and the others still run; a backend that
cannot purge (the in-memory and SQLite checkpoint stores, the in-memory webhook
store) is recorded under :attr:`~RuntimeRetentionReport.skipped`, which is not a
failure.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from baselith.core.config.retention import RetentionConfig, get_retention_config
from baselith.core.observability.logging import get_logger
from baselith.core.privacy.holds import held_keys

logger = get_logger(__name__)

__all__ = [
    "RuntimeRetentionReport",
    "sweep_runtime_retention",
    "warn_unbounded_growth",
]

_DAY = 86_400.0

#: The tables each horizon bounds, for the boot warning.
_TABLES: dict[str, tuple[str, ...]] = {
    "checkpoints": ("agent_checkpoints", "agent_checkpoint_history"),
    "tool_ledger": ("tool_invocations",),
    "webhook_deliveries": ("webhook_deliveries",),
    "a2a_tasks": ("a2a_tasks",),
    "webhook_outbox": ("webhook_outbox",),
}

#: The setting that bounds each, for the boot warning.
_SETTINGS: dict[str, str] = {
    "checkpoints": "RETENTION_CHECKPOINT_DAYS",
    "tool_ledger": "RETENTION_TOOL_LEDGER_DAYS",
    "webhook_deliveries": "RETENTION_WEBHOOK_DELIVERY_DAYS",
    "a2a_tasks": "RETENTION_A2A_TASK_DAYS",
    "webhook_outbox": "RETENTION_WEBHOOK_OUTBOX_DAYS",
}


@dataclass
class RuntimeRetentionReport:
    """Outcome of one runtime-retention sweep."""

    purged: dict[str, int] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)

    @property
    def total(self) -> int:
        """Rows deleted across every swept table."""
        return sum(self.purged.values())

    @property
    def complete(self) -> bool:
        """Whether every configured sweep ran to the end."""
        return not self.failed


# --------------------------------------------------------------------------- #
# Resolving the stores (each one only when its horizon is on)
# --------------------------------------------------------------------------- #


def _postgres_enabled() -> bool:
    from baselith.core.config.storage import get_storage_config

    return bool(get_storage_config().postgres_enabled)


def _checkpoint_store() -> Any:
    from baselith.core.orchestration.checkpoint_factory import (
        get_default_checkpoint_store,
    )

    return get_default_checkpoint_store()


def _tool_ledger() -> Any:
    from baselith.core.orchestration.ledger_factory import get_tool_ledger

    return get_tool_ledger()


def _webhook_store() -> Any:
    from baselith.core.webhooks.service import get_webhook_service

    return get_webhook_service().store


def _outbox() -> Any:
    from baselith.core.webhooks.service import _configured_outbox

    return _configured_outbox()


def _a2a_store() -> Any:
    if not _postgres_enabled():
        return None
    from baselith.core.a2a.task_store_postgres import PostgresTaskStore

    return PostgresTaskStore()


def _user_memory_service() -> Any:
    from baselith.core.services.user_memory.service import get_user_memory_service

    return get_user_memory_service()


def _user_memory_days() -> int:
    """The horizon of the facts users stated, ``0`` while the feature is off.

    Not opt-in like the others: where memories are learned, they expire.
    """
    from baselith.core.config.memory import get_user_memory_config

    config = get_user_memory_config()
    return config.retention_days if config.enabled else 0


async def _purge(store: Any, method: str, *args: Any, **kwargs: Any) -> int | None:
    """Call ``store.<method>``; ``None`` when the store has no such operation.

    ``held`` is passed only when something is: a store that cannot leave rows out
    then refuses the argument, and its step fails instead of deleting them.
    """
    operation: Callable[..., Awaitable[int]] | None = getattr(store, method, None)
    if store is None or not callable(operation):
        return None
    held = await held_keys()
    if held:
        kwargs["held"] = held
    return int(await operation(*args, **kwargs))


async def sweep_runtime_retention(
    config: RetentionConfig | None = None,
) -> RuntimeRetentionReport:
    """Apply every configured runtime-retention horizon once.

    Cross-tenant by nature (it deletes expired rows of every tenant), so the
    caller runs it under :func:`~baselith.core.db.connection.system_tenant_scope`
    exactly as the privacy sweep is; each store also binds the ``system`` identity
    itself for its own delete.

    Args:
        config: Retention settings; ``None`` reads them.

    Returns:
        What was purged, what failed and what a backend could not do.
    """
    cfg = config or get_retention_config()
    now = time.time()
    report = RuntimeRetentionReport()

    async def _checkpoints(days: int) -> int | None:
        return await _purge(_checkpoint_store(), "purge_terminal", days * _DAY)

    async def _ledger(days: int) -> int | None:
        return await _purge(_tool_ledger(), "purge_completed_before", days * _DAY)

    async def _deliveries(days: int) -> int | None:
        return await _purge(
            _webhook_store(),
            "purge_deliveries_before",
            now - days * _DAY,
            finished_only=True,
        )

    async def _tasks(days: int) -> int | None:
        return await _purge(_a2a_store(), "purge_terminal", days * _DAY)

    async def _outbox_dead(days: int) -> int | None:
        return await _purge(_outbox(), "purge_dead", days * _DAY)

    async def _user_memories(days: int) -> int | None:
        # It reads the holds itself, and has a column for the person.
        return int(await _user_memory_service().purge_expired(days * _DAY))

    steps: dict[str, Callable[[int], Awaitable[int | None]]] = {
        "checkpoints": _checkpoints,
        "tool_ledger": _ledger,
        "webhook_deliveries": _deliveries,
        "a2a_tasks": _tasks,
        "webhook_outbox": _outbox_dead,
        "user_memories": _user_memories,
    }
    horizons = {**cfg.horizons, "user_memories": _user_memory_days()}
    for name, days in horizons.items():
        if days <= 0:
            continue
        try:
            removed = await steps[name](days)
        except Exception as exc:
            report.failed[name] = type(exc).__name__
            logger.error(
                "runtime_retention_failed",
                extra={"table": name, "error": str(exc)},
            )
            continue
        if removed is None:
            report.skipped[name] = "the configured backend cannot purge"
            continue
        report.purged[name] = removed
    if report.purged or report.failed:
        logger.info(
            "runtime_retention_sweep",
            extra={
                "purged": dict(report.purged),
                "failed": dict(report.failed),
                "skipped": dict(report.skipped),
            },
        )
    return report


# --------------------------------------------------------------------------- #
# The boot warning
# --------------------------------------------------------------------------- #


def _in_use(name: str) -> bool:
    """Whether the deployment runs the subsystem whose table ``name`` bounds."""
    try:
        if not _postgres_enabled():
            return False
        if name == "checkpoints":
            from baselith.core.orchestration.checkpoint_factory import (
                resolved_checkpoint_backend,
            )

            return resolved_checkpoint_backend() == "postgres"
        if name in {"webhook_deliveries", "webhook_outbox"}:
            from baselith.core.config.webhooks import get_webhook_config

            return get_webhook_config().store == "postgres"
        if name == "tool_ledger":
            from baselith.core.config.orchestration import get_orchestration_config

            return get_orchestration_config().tool_ledger in {"auto", "postgres"}
        return True
    except Exception:  # silent-ok: a probe failing must not hide the warning
        logger.debug("runtime_retention_probe_failed", exc_info=True)
        return True


def unbounded_tables(
    config: RetentionConfig | None = None,
) -> dict[str, tuple[str, ...]]:
    """Tables that grow without a bound, keyed by the setting that would bound them.

    Only tables of subsystems the deployment runs on Postgres are listed.
    """
    cfg = config or get_retention_config()
    return {
        _SETTINGS[name]: _TABLES[name]
        for name, days in cfg.horizons.items()
        if days <= 0 and _in_use(name)
    }


def warn_unbounded_growth(config: RetentionConfig | None = None) -> list[str]:
    """Log a WARNING naming the runtime tables that nothing ever trims.

    Called once at boot. Silent when every table in use has a horizon.

    Returns:
        The names of the tables named in the warning (empty when none).
    """
    pending = unbounded_tables(config)
    if not pending:
        return []
    tables = sorted({table for names in pending.values() for table in names})
    logger.warning(
        "runtime_state_grows_without_bound: %s keep every finished row forever "
        "(retention is opt-in); set %s to bound them",
        ", ".join(tables),
        ", ".join(sorted(pending)),
        extra={"tables": tables, "settings": sorted(pending)},
    )
    return tables
