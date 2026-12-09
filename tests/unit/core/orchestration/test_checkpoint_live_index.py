"""The queries that look for live runs spell the predicate of the partial indexes.

Migration 018 builds ``ix_agent_checkpoints_live`` and ``ix_a2a_tasks_live`` over
the rows crash recovery and the orphan sweep ask for. PostgreSQL uses a partial
index only when it can prove the query's ``WHERE`` implies the index predicate,
which it cannot for a bound array (``status = ANY($1)``) once a prepared
statement runs on a generic plan: the planner then reads every finished run.
These tests pin the textual contract, since the suite has no planner to ask.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from baselith.core.a2a.task_store_postgres import _SELECT_ORPHANS
from baselith.core.a2a.types import TaskState
from baselith.core.orchestration.checkpoint import RESUMABLE_STATUSES
from baselith.core.orchestration.checkpoint_postgres_sql import (
    _resumable_query,
)

VERSIONS = (
    Path(__file__).resolve().parents[4]
    / "baselith"
    / "core"
    / "db"
    / "migrations"
    / "versions"
)


def _indexes() -> dict[str, tuple[str, str, str]]:
    spec = importlib.util.spec_from_file_location(
        "mig_018", VERSIONS / "018_live_run_partial_indexes.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return {
        name: (table, columns, where) for name, table, columns, where in module.INDEXES
    }


def _in_list(statuses: tuple[str, ...]) -> str:
    return "status IN (" + ", ".join(f"'{s}'" for s in statuses) + ")"


def test_the_checkpoint_index_covers_exactly_the_resumable_statuses() -> None:
    _, _, predicate = _indexes()["ix_agent_checkpoints_live"]
    assert predicate == _in_list(RESUMABLE_STATUSES)


def test_the_a2a_index_covers_the_states_the_orphan_sweep_asks_for() -> None:
    _, _, predicate = _indexes()["ix_a2a_tasks_live"]
    assert predicate == _in_list((TaskState.SUBMITTED.value, TaskState.WORKING.value))


def test_list_resumable_carries_the_index_predicate_as_text() -> None:
    _, _, predicate = _indexes()["ix_agent_checkpoints_live"]
    for tenant in (None, "acme"):
        sql, params = _resumable_query(tenant, 50)
        assert f"WHERE {predicate}" in sql
        assert "ANY(" not in sql, "a bound array cannot prove the index predicate"
        assert params[-1] == 50
    assert _resumable_query("acme", 5)[1][0] == "acme"


def test_the_orphan_sweep_carries_the_index_predicate_as_text() -> None:
    _, _, predicate = _indexes()["ix_a2a_tasks_live"]
    assert predicate in _SELECT_ORPHANS


def test_the_indexes_do_not_include_updated_at() -> None:
    """Every step rewrites ``updated_at``; an index on it would make each write non-HOT."""
    for table, columns, _ in _indexes().values():
        assert "updated_at" not in columns, table
