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
"""

from __future__ import annotations

from typing import Any

from baselith.core.context import get_tenant_or_default
from baselith.core.observability.logging import get_logger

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
        for run_id in run_ids[:MAX_EXPORTED_RUNS]:
            checkpoint = await store.load(run_id)
            if checkpoint is None:
                continue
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


def register_run_state_provider() -> None:
    """Register :class:`RunStateDataProvider` with the global DSR registry.

    Idempotent: the registry replaces a provider by name.
    """
    from baselith.core.privacy.service import register_data_provider

    register_data_provider(RunStateDataProvider())
