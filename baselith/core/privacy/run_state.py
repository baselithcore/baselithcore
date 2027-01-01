"""DSR provider for durable run state: checkpoints, their history and the tool ledger.

``interactions`` and ``feedback`` are not the only place a person's data lands
when they use an agent. A durable run keeps the query that started it, every
tool result and the final answer (``agent_checkpoints``), a full copy of that
state per saved version (``agent_checkpoint_history``) and one row per tool call
(``tool_invocations``). Subject erasure used to reach none of them while the
route reported the request complete.

**Which store.** The provider asks the process-wide checkpoint store
(Postgres, SQLite file or in-memory, per ``ORCHESTRATOR_CHECKPOINT_BACKEND``),
so it follows whatever the deployment runs. An in-memory store is per process:
a worker that did not run the request keeps its own runs until they are evicted,
which is one more reason a multi-worker deployment wants a durable backend.

**What identifies the subject.** Nothing in the tables does; see
:mod:`baselith.core.orchestration.checkpoint_erasure` for the two paths read from
the run's own document. A run that recorded no user identity is not reachable by
a subject request, and neither is a tool-ledger row whose run is already gone:
the ledger holds a ``run_id`` and no user, so it is erased *through* the runs
found, never by guesswork.

**Ordering.** The ledger rows are removed first and the runs last. The runs are
how the next attempt finds the ledger rows, so a failure part-way leaves the
request retryable instead of leaving rows nothing can name any more.

Every query is scoped to the active tenant
(:func:`~baselith.core.context.get_tenant_or_default`), exactly as
:class:`~baselith.core.privacy.postgres.PostgresDataProvider` does.

**Retention.** The same data is personal data, so the provider also takes part in
the retention sweep (:class:`~baselith.core.privacy.provider.RetentionProvider`):
when ``PRIVACY_RETENTION_DAYS`` is set, finished (``completed``/``failed``) runs,
their history snapshots and completed tool-ledger rows older than that horizon
are deleted along with the interactions. Runs that are ``running`` or
``awaiting_approval`` are never touched, and neither are the runs and the ledger
rows of a person under a destruction hold; while a tenant has a hold, its rows that
cannot be tied to a person wait too. The sweep is global (every tenant), like
the rest of retention. A backend that cannot purge (the in-memory and SQLite
stores) simply keeps its runs.
"""

from __future__ import annotations

from typing import Any

from baselith.core.context import get_tenant_or_default
from baselith.core.observability.logging import get_logger
from baselith.core.privacy.holds import held_keys

logger = get_logger(__name__)

__all__ = ["RunStateDataProvider", "register_run_state_provider"]

#: Runs an export names before it stops and says so.
MAX_EXPORTED_RUNS = 1000


def _checkpoint_store() -> Any:
    """The process-wide checkpoint store, or ``None`` when checkpointing is off."""
    from baselith.core.orchestration.checkpoint_factory import (
        get_default_checkpoint_store,
    )

    return get_default_checkpoint_store()


def _ledger_in_use() -> bool:
    """Whether the Postgres tool-call ledger can hold rows for this deployment."""
    from baselith.core.config import get_storage_config

    return bool(getattr(get_storage_config(), "postgres_enabled", False))


async def erase_ledger_rows(run_ids: list[str], tenant_id: str) -> int:
    """Delete the tool-call ledger rows of ``run_ids`` (see ``checkpoint_erasure``)."""
    from baselith.core.orchestration import checkpoint_erasure

    return await checkpoint_erasure.erase_ledger_rows(run_ids, tenant_id)


#: Runs loaded per statement when a store can load several at once.
_LOAD_CHUNK = 100


async def _load_runs(store: Any, run_ids: list[str]) -> list[Any]:
    """The checkpoints of ``run_ids`` that still exist, in order.

    One ``run_id = ANY(...)`` statement per :data:`_LOAD_CHUNK` runs when the
    store implements ``load_many``; otherwise one ``load`` per run, as before.
    """
    bulk = getattr(store, "load_many", None)
    found: list[Any] = []
    if not callable(bulk):
        for run_id in run_ids:
            checkpoint = await store.load(run_id)
            if checkpoint is not None:
                found.append(checkpoint)
        return found
    for start in range(0, len(run_ids), _LOAD_CHUNK):
        chunk = run_ids[start : start + _LOAD_CHUNK]
        loaded = await bulk(chunk)
        found.extend(loaded[run_id] for run_id in chunk if run_id in loaded)
    return found


class RunStateDataProvider:
    """DSR provider over durable run state.

    Satisfies :class:`~baselith.core.privacy.provider.DataProvider`. The opaque
    ``subject_id`` is matched against the user identity each run recorded.
    """

    name = "run_state"

    @staticmethod
    def _store() -> Any:
        store = _checkpoint_store()
        if store is not None and not (
            hasattr(store, "find_subject_runs") and hasattr(store, "erase_runs")
        ):
            # An unreachable store must fail the request, not read as "empty".
            raise NotImplementedError(
                f"checkpoint store {type(store).__name__} cannot find or erase "
                "runs by data subject"
            )
        return store

    async def export(self, subject_id: str) -> dict[str, Any]:
        """The subject's runs: what was asked, answered and when (right to access).

        Tool results and recorded steps are not exported (they are erased with
        the run); the bundle names each run and what the subject typed and was
        told. Stops at :data:`MAX_EXPORTED_RUNS` and says so.
        """
        store = self._store()
        if store is None:
            return {"runs": [], "truncated": False}
        run_ids = await store.find_subject_runs(subject_id, get_tenant_or_default())
        runs: list[dict[str, Any]] = []
        for checkpoint in await _load_runs(store, run_ids[:MAX_EXPORTED_RUNS]):
            runs.append(
                {
                    "run_id": checkpoint.run_id,
                    "status": checkpoint.status,
                    "query": checkpoint.query,
                    "intent": checkpoint.intent,
                    "answer": checkpoint.answer,
                    "error": checkpoint.error,
                    "created_at": checkpoint.created_at,
                    "updated_at": checkpoint.updated_at,
                }
            )
        return {"runs": runs, "truncated": len(run_ids) > MAX_EXPORTED_RUNS}

    async def erase(self, subject_id: str) -> int:
        """Delete the subject's runs, their history and their tool-ledger rows.

        Returns:
            Rows and runs removed across the stores reached. ``0`` is a true
            zero: no run recorded this subject (or checkpointing is off).

        Raises:
            NotImplementedError: The configured store cannot erase by subject.
                The service records it as a failed provider, never as success.
        """
        store = self._store()
        if store is None:
            return 0
        tenant = get_tenant_or_default()
        run_ids = await store.find_subject_runs(subject_id, tenant)
        if not run_ids:
            return 0
        removed = 0
        if _ledger_in_use():
            removed += await erase_ledger_rows(run_ids, tenant)
        removed += int(await store.erase_runs(run_ids, tenant))
        return removed

    async def purge_expired(self, older_than_seconds: int) -> int:
        """Delete finished runs and completed ledger rows past the horizon.

        The retention half of the provider (see the module docstring): global
        across tenants and run under the maintenance identity by the scheduler,
        in bounded batches. Only ``completed`` and ``failed`` runs are selected,
        never one that is ``running`` or waiting for approval.

        Returns:
            Runs and ledger rows removed; ``0`` when checkpointing is off or the
            store cannot purge.

        Raises:
            HoldsUnavailableError: The destruction holds could not be read, so
                nothing was deleted.
        """
        held = await held_keys()
        # Only when there is something to keep: a store that cannot leave rows out
        # then refuses the argument, and the sweep fails instead of deleting them.
        keep = {"held": held} if held else {}
        removed = 0
        # The ledger first: its rows are tied to a person through their run.
        if _ledger_in_use():
            removed += await _purge_ledger(older_than_seconds, keep)
        store = _checkpoint_store()
        purge = getattr(store, "purge_terminal", None)
        if callable(purge):
            removed += int(await purge(float(older_than_seconds), **keep))
        return removed


async def _purge_ledger(older_than_seconds: int, keep: dict[str, list[str]]) -> int:
    """Completed tool-ledger rows older than the horizon (``0`` without a ledger)."""
    from baselith.core.orchestration.ledger_factory import get_tool_ledger

    ledger = get_tool_ledger()
    purge = getattr(ledger, "purge_completed_before", None)
    if not callable(purge):
        return 0
    return int(await purge(float(older_than_seconds), **keep))


def register_run_state_provider() -> None:
    """Register :class:`RunStateDataProvider` with the global DSR registry.

    Idempotent: the registry replaces a provider by name.
    """
    from baselith.core.privacy.service import register_data_provider

    register_data_provider(RunStateDataProvider())
