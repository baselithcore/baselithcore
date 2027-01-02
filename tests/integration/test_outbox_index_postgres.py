"""Integration test: counting and purging dead events uses the partial index.

Runs only with the real-database opt-in::

    docker compose up -d postgres
    BASELITH_TEST_REAL_DB=1 python -m pytest tests/integration/test_outbox_index_postgres.py

Whether a partial index can serve a statement is the planner's decision, so only a
server can show it.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from baselith.core.webhooks.outbox import OutboxState
from baselith.core.webhooks.outbox_postgres import _COUNT, _PURGE_DEAD
from tests.integration.test_migration_upgrade import (
    _alembic,
    _conninfo,
    real_db,
    scratch_db,
)

__all__ = ["real_db", "scratch_db"]  # fixtures

pytestmark = [pytest.mark.integration]


def _vacuum_until_all_visible(conn: Any, *, timeout: float = 30.0) -> None:
    """Vacuum until every page is marked visible to all.

    An index-only scan is cheap only on such pages. A transaction open at that
    moment in the same database, autovacuum's own included, makes VACUUM leave
    them unmarked, and the planner then rightly reads the table instead.
    """
    deadline = time.monotonic() + timeout
    while True:
        conn.execute("VACUUM ANALYZE webhook_outbox")
        visible, pages = conn.execute(
            "SELECT relallvisible, relpages FROM pg_class "
            "WHERE oid = 'webhook_outbox'::regclass"
        ).fetchone()
        if visible == pages:
            return
        assert time.monotonic() < deadline, f"{visible} of {pages} pages visible"
        time.sleep(0.2)


def test_the_outbox_statements_are_served_by_the_partial_indexes(
    scratch_db: str,
) -> None:
    import psycopg

    _alembic(scratch_db, ("upgrade", "head"))
    with psycopg.connect(_conninfo(scratch_db), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO webhook_outbox "
            "(id, event_type, payload, status, next_attempt_at, created_at) "
            "SELECT g::text, 'e', jsonb_build_object('x', repeat(md5(g::text), 20)), "
            "CASE WHEN g % 200 = 0 THEN 'pending' ELSE 'dead' END, 0, extract(epoch FROM now()) - g "
            "FROM generate_series(1, 20000) g"
        )
        _vacuum_until_all_visible(conn)

        def plan(statement: str, params: tuple[object, ...] = ()) -> str:
            rows = conn.execute(f"EXPLAIN {statement}", params)
            return "\n".join(row[0] for row in rows)

        assert "ix_webhook_outbox_dead" in plan(_PURGE_DEAD, (30 * 86400, [], 100))
        # The gauge repeats for ever, so it runs prepared: planned without values.
        conn.execute("SET plan_cache_mode = force_generic_plan")
        assert "ix_webhook_outbox_due" in plan(_COUNT[OutboxState.PENDING])
        assert "ix_webhook_outbox_dead" in plan(_COUNT[OutboxState.DEAD])

    _alembic(scratch_db, ("downgrade", "-1"), ("upgrade", "head"))
