"""Integration test: the retention, bulk-read and sweep statements run against the real schema.

Runs only with ``BASELITH_TEST_REAL_DB=1`` and a reachable PostgreSQL whose user
may ``CREATE DATABASE``. The suite mocks psycopg, so a green unit run says
nothing about whether these statements are valid SQL for the tables the
migrations create; here the shipped statement text is executed, unchanged, on a
database migrated to head:

* every retention delete removes only terminal / finished / dead / expired rows
  (``running`` and ``awaiting_approval`` checkpoints, pending deliveries and
  outbox entries, ``in_flight`` ledger rows and live A2A tasks survive any age),
  takes its history snapshots with it, and works in bounded batches;
* the run-state projection and the multi-run load agree with ``load``;
* the batched A2A orphan update is conditional per row.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

pytestmark = [pytest.mark.integration]


def _conninfo(dbname: str | None = None) -> str:
    from baselith.core.config import get_storage_config

    config = get_storage_config()
    return (
        f"postgresql://{config.db_user}:{config.db_password.get_secret_value()}"
        f"@{config.db_host}:{config.db_port}/{dbname or config.db_name}"
    )


def _real_db() -> bool:
    if os.environ.get("BASELITH_TEST_REAL_DB", "").strip().lower() not in {
        "1",
        "true",
        "yes",
    }:
        return False
    try:
        import psycopg

        with psycopg.connect(_conninfo(), connect_timeout=3) as conn:
            return conn.execute("SELECT 1").fetchone() == (1,)
    except Exception:
        return False


@pytest.fixture(scope="module")
def db() -> Iterator[Any]:
    """A throwaway database migrated to head, as an autocommit connection."""
    if not _real_db():
        pytest.skip("set BASELITH_TEST_REAL_DB=1 and run PostgreSQL")
    import psycopg

    name = f"bl_retention_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(_conninfo(), autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    script = (
        "from alembic import command\n"
        "from baselith.core.db.migration_config import build_alembic_config\n"
        "command.upgrade(build_alembic_config(), 'head')\n"
    )
    env = {**os.environ, "DB_NAME": name}
    env.pop("DATABASE_URL", None)
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    conn = psycopg.connect(_conninfo(name), autocommit=True)
    try:
        yield conn
    finally:
        conn.close()
        with psycopg.connect(_conninfo(), autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _count(conn: Any, table: str, where: str = "TRUE") -> int:
    return int(
        conn.execute(f"SELECT count(*) FROM {table} WHERE {where}").fetchone()[0]
    )


def _delete_in_batches(
    conn: Any, statement: str, params: tuple[Any, ...], size: int
) -> int:
    """What ``delete_in_batches`` does, on a real connection: loop until short."""
    total = 0
    while True:
        removed = conn.execute(statement, (*params, size)).rowcount
        total += removed
        if removed < size:
            return total


# --------------------------------------------------------------------------- #
# Checkpoints
# --------------------------------------------------------------------------- #


def test_checkpoint_purge_takes_only_old_terminal_runs_and_their_history(
    db: Any,
) -> None:
    from baselith.core.orchestration.checkpoint_postgres_sql import _PURGE_TERMINAL

    db.execute("DELETE FROM agent_checkpoint_history")
    db.execute("DELETE FROM agent_checkpoints")
    old = "now() - interval '40 days'"
    rows = [
        # run_id, status, age, owner lease (seconds from now, None = no lease)
        ("old-completed", "completed", old, None),
        ("old-failed", "failed", old, None),
        ("old-running", "running", old, None),
        ("old-awaiting", "awaiting_approval", old, None),
        ("old-unknown", "cancelled", old, None),
        ("old-leased", "completed", old, 3600),
        ("new-completed", "completed", "now()", None),
    ]
    for run_id, status, age, lease in rows:
        db.execute(
            "INSERT INTO agent_checkpoints (run_id, status, data, updated_at, owner, "
            "lease_expires_at) VALUES (%s, %s, '{}'::jsonb, " + age + ", %s, "
            "CASE WHEN %s::float8 IS NULL THEN NULL "
            "ELSE EXTRACT(EPOCH FROM now()) + %s::float8 END)",
            (run_id, status, "w" if lease else None, lease, lease),
        )
        db.execute(
            "INSERT INTO agent_checkpoint_history (run_id, version, data) "
            "VALUES (%s, 1, '{}'::jsonb), (%s, 2, '{}'::jsonb)",
            (run_id, run_id),
        )

    removed = _delete_in_batches(db, _PURGE_TERMINAL, (30 * 86400.0, [], []), size=1)

    assert removed == 2  # old-completed, old-failed
    survivors = {
        r[0] for r in db.execute("SELECT run_id FROM agent_checkpoints").fetchall()
    }
    assert survivors == {
        "old-running",
        "old-awaiting",
        "old-unknown",
        "old-leased",
        "new-completed",
    }
    history = {
        r[0] for r in db.execute("SELECT DISTINCT run_id FROM agent_checkpoint_history")
    }
    assert history == survivors  # the snapshots of the purged runs went with them


# --------------------------------------------------------------------------- #
# The other retention deletes
# --------------------------------------------------------------------------- #


def test_a2a_purge_takes_only_old_terminal_tasks(db: Any) -> None:
    from baselith.core.a2a.task_store_postgres import _PURGE_TERMINAL

    db.execute("DELETE FROM a2a_tasks")
    now = time.time()
    for task_id, status, age in [
        ("done", "completed", 90),
        ("cancelled", "canceled", 90),
        ("failed", "failed", 90),
        ("rejected", "rejected", 90),
        ("working", "working", 90),
        ("submitted", "submitted", 90),
        ("input", "input-required", 90),
        ("auth", "auth-required", 90),
        ("unknown", "unknown", 90),
        ("fresh", "completed", 1),
    ]:
        db.execute(
            "INSERT INTO a2a_tasks (task_id, status, data, updated_at) "
            "VALUES (%s, %s, '{}'::jsonb, %s)",
            (task_id, status, now - age * 86400),
        )

    removed = _delete_in_batches(db, _PURGE_TERMINAL, (now - 30 * 86400, []), size=2)

    assert removed == 4
    left = {r[0] for r in db.execute("SELECT task_id FROM a2a_tasks").fetchall()}
    assert left == {"working", "submitted", "input", "auth", "unknown", "fresh"}


def test_outbox_purge_takes_only_old_dead_entries(db: Any) -> None:
    from baselith.core.webhooks.outbox_postgres import _PURGE_DEAD

    db.execute("DELETE FROM webhook_outbox")
    now = time.time()
    for entry_id, status, age in [
        ("dead-old", "dead", 90),
        ("dead-new", "dead", 1),
        ("pending-old", "pending", 90),
    ]:
        db.execute(
            "INSERT INTO webhook_outbox (id, event_type, status, next_attempt_at, "
            "created_at) VALUES (%s, 't', %s, 0, %s)",
            (entry_id, status, now - age * 86400),
        )

    removed = _delete_in_batches(db, _PURGE_DEAD, (30 * 86400.0, []), size=10)

    assert removed == 1
    left = {r[0] for r in db.execute("SELECT id FROM webhook_outbox").fetchall()}
    assert left == {"dead-new", "pending-old"}


def test_webhook_delivery_purge_can_keep_unfinished_deliveries(db: Any) -> None:
    from baselith.core.webhooks.store_postgres import (
        _PURGE_DELIVERIES,
        _PURGE_FINISHED_DELIVERIES,
    )

    now = time.time()

    def seed() -> None:
        db.execute("DELETE FROM webhook_deliveries")
        for delivery_id, status in [
            ("ok", "success"),
            ("bad", "failed"),
            ("wait", "pending"),
        ]:
            db.execute(
                "INSERT INTO webhook_deliveries (id, endpoint_id, event_id, event_type, "
                "url, status, created_at) VALUES (%s, 'e', 'ev', 't', 'https://x', %s, %s)",
                (delivery_id, status, now - 90 * 86400),
            )

    seed()
    assert (
        _delete_in_batches(db, _PURGE_FINISHED_DELIVERIES, (now - 30 * 86400, []), 1)
        == 2
    )
    assert {
        r[0] for r in db.execute("SELECT id FROM webhook_deliveries").fetchall()
    } == {"wait"}
    seed()
    assert _delete_in_batches(db, _PURGE_DELIVERIES, (now - 30 * 86400, []), 10) == 3


def test_ledger_purge_takes_only_old_completed_rows(db: Any) -> None:
    from baselith.core.orchestration.idempotency_postgres import _PURGE

    db.execute("DELETE FROM tool_invocations")
    for key, status, age in [
        ("done-old", "completed", "40 days"),
        ("done-new", "completed", "1 hour"),
        ("flying-old", "in_flight", "40 days"),
        ("failed-old", "failed", "40 days"),
    ]:
        db.execute(
            "INSERT INTO tool_invocations (key, run_id, tool, status, created_at, "
            "updated_at) VALUES (%s, 'r', 't', %s, now() - %s::interval, "
            "now() - %s::interval)",
            (key, status, age, age),
        )

    removed = _delete_in_batches(db, _PURGE, (30 * 86400.0, 30 * 86400.0), size=10)

    assert removed == 1
    left = {r[0] for r in db.execute("SELECT key FROM tool_invocations").fetchall()}
    assert left == {"done-new", "flying-old", "failed-old"}


def test_online_eval_purge_runs(db: Any) -> None:
    from baselith.core.evaluation.online_store_postgres import _PURGE

    db.execute("DELETE FROM online_eval_results")
    for result_id, age in [("old", 90 * 86400), ("new", 10)]:
        db.execute(
            "INSERT INTO online_eval_results (id, intent, source, score, quality, "
            "created_at) VALUES (%s, 'qa', 'checks', 1.0, 'good', %s)",
            (result_id, time.time() - age),
        )

    assert _delete_in_batches(db, _PURGE, (time.time() - 30 * 86400, []), 10) == 1


def test_privacy_retention_deletes_children_first_and_in_batches(db: Any) -> None:
    from baselith.core.privacy.postgres import (
        _PURGE_CHAT_FEEDBACK,
        _PURGE_FEEDBACK,
        _PURGE_INTERACTIONS,
    )

    db.execute("DELETE FROM feedback")
    db.execute("DELETE FROM interactions")
    db.execute("DELETE FROM chat_feedback")
    for i in range(5):
        db.execute(
            "INSERT INTO interactions (id, user_id, timestamp) VALUES (%s, 'u', "
            "now() - interval '90 days')",
            (uuid.UUID(int=i + 1),),
        )
        db.execute(
            "INSERT INTO feedback (id, interaction_id, score) VALUES (%s, %s, 1)",
            (uuid.UUID(int=100 + i), uuid.UUID(int=i + 1)),
        )
    db.execute(
        "INSERT INTO interactions (id, user_id) VALUES (%s, 'fresh')",
        (uuid.UUID(int=999),),
    )
    db.execute(
        "INSERT INTO chat_feedback (query, answer, feedback, timestamp) VALUES "
        "('q', 'a', 'positive', now() - interval '90 days')"
    )
    horizon = (30 * 86400, [])

    assert _delete_in_batches(db, _PURGE_FEEDBACK, horizon, 2) == 5
    assert _delete_in_batches(db, _PURGE_INTERACTIONS, horizon, 2) == 5
    assert _delete_in_batches(db, _PURGE_CHAT_FEEDBACK, horizon, 2) == 1
    assert _count(db, "interactions") == 1


def test_tenant_purge_statement_deletes_one_tenants_rows_by_address(db: Any) -> None:
    db.execute("DELETE FROM a2a_tasks")
    for i in range(7):
        db.execute(
            "INSERT INTO a2a_tasks (task_id, tenant_id, status, data, updated_at) "
            "VALUES (%s, %s, 'completed', '{}'::jsonb, 0)",
            (f"t{i}", "gone" if i < 5 else "kept"),
        )
    statement = (
        'DELETE FROM "a2a_tasks" WHERE tenant_id = %s AND ctid = ANY('
        'ARRAY(SELECT ctid FROM "a2a_tasks" WHERE tenant_id = %s LIMIT %s))'
    )

    assert _delete_in_batches(db, statement, ("gone", "gone"), 2) == 5
    assert _count(db, "a2a_tasks", "tenant_id = 'kept'") == 2


# --------------------------------------------------------------------------- #
# Bulk reads
# --------------------------------------------------------------------------- #


def test_run_state_projection_agrees_with_load(db: Any) -> None:
    import json

    from baselith.core.orchestration.checkpoint_postgres_sql import (
        _LOAD_MANY,
        _RUN_STATES,
    )
    from baselith.core.orchestration.checkpoint_projection import (
        state_from_checkpoint,
        state_from_row,
    )

    db.execute("DELETE FROM agent_checkpoint_history")
    db.execute("DELETE FROM agent_checkpoints")
    now = time.time()
    docs = {
        "plain": {"run_id": "plain", "updated_at": now - 5, "plugin_data": {}},
        "beating": {
            "run_id": "beating",
            "updated_at": now - 500,
            "plugin_data": {"loop_last_progress_at": now - 10},
        },
        "yielded": {
            "run_id": "yielded",
            "updated_at": now - 50,
            "plugin_data": {"yielded_for_shutdown": True},
        },
        "bare": {"run_id": "bare"},
        "odd": {"run_id": "odd", "updated_at": "not-a-number", "plugin_data": []},
        "chat": {"run_id": "chat", "intent": "qa", "inputs": {}},
        "early": {"run_id": "early", "intent": None, "inputs": {"_policy": {}}},
        "empty": {"run_id": "empty", "intent": "", "inputs": None},
    }
    for run_id, doc in docs.items():
        db.execute(
            "INSERT INTO agent_checkpoints (run_id, tenant_id, status, data, owner, "
            "lease_expires_at) VALUES (%s, 'acme', 'running', %s::jsonb, "
            "CASE WHEN %s = 'plain' THEN 'w1' END, "
            "CASE WHEN %s = 'plain' THEN EXTRACT(EPOCH FROM now()) + 60 END)",
            (run_id, json.dumps(doc), run_id, run_id),
        )

    from psycopg.rows import dict_row

    with db.cursor(row_factory=dict_row) as cur:
        cur.execute(_RUN_STATES, (list(docs) + ["missing"],))
        states = {r["run_id"]: state_from_row(r) for r in cur.fetchall()}
        cur.execute(_LOAD_MANY, (list(docs) + ["missing"],))
        loaded = cur.fetchall()

    assert set(states) == set(docs)  # the missing run is simply absent
    assert len(loaded) == len(docs)
    assert states["plain"].lease_live() and states["plain"].owner == "w1"
    assert states["plain"].tenant_id == "acme"
    assert states["beating"].last_progress_at == pytest.approx(now - 10)
    assert states["yielded"].yielded and not states["plain"].yielded
    assert states["bare"].last_progress_at == 0.0
    assert states["odd"].last_progress_at == 0.0  # a malformed stamp never errors
    assert (
        states["bare"].lease_expires_at is None
    )  # unleased: the silence guard applies
    # The projection of a run equals the projection of the same run, loaded whole.
    from baselith.core.orchestration.checkpoint import Checkpoint

    for run_id in ("plain", "beating", "yielded"):
        whole = state_from_checkpoint(Checkpoint.from_dict(docs[run_id]))
        assert states[run_id].last_progress_at == pytest.approx(whole.last_progress_at)
        assert states[run_id].yielded == whole.yielded
    orchestrated = {run_id for run_id, state in states.items() if state.orchestrated}
    assert orchestrated == {"chat", "early"}


# --------------------------------------------------------------------------- #
# The batched A2A orphan update
# --------------------------------------------------------------------------- #


def test_orphan_update_is_conditional_per_row(db: Any) -> None:
    from baselith.core.a2a.task_store_postgres import _FAIL_ORPHANS

    db.execute("DELETE FROM a2a_tasks")
    for task_id in ("a", "b", "c"):
        db.execute(
            "INSERT INTO a2a_tasks (task_id, tenant_id, status, data, updated_at) "
            "VALUES (%s, 'acme', 'working', '{}'::jsonb, 100)",
            (task_id,),
        )
    # ``b`` moved after the sweep read it.
    db.execute("UPDATE a2a_tasks SET updated_at = 200 WHERE task_id = 'b'")

    rows = db.execute(
        _FAIL_ORPHANS,
        (
            "failed",
            999.0,
            ["a", "b", "c"],
            ["acme", "acme", "acme"],
            ["working", "working", "working"],
            [100.0, 100.0, 100.0],
            ['{"id": "a"}', '{"id": "b"}', '{"id": "c"}'],
        ),
    ).fetchall()

    assert sorted(r[0] for r in rows) == ["a", "c"]
    states = dict(db.execute("SELECT task_id, status FROM a2a_tasks").fetchall())
    assert states == {"a": "failed", "b": "working", "c": "failed"}
