"""Integration test: checkpoint history is tenant-isolated, and the posture probe reads it.

Runs only with ``BASELITH_TEST_REAL_DB=1`` and a reachable PostgreSQL whose
configured user may ``CREATE DATABASE`` and ``CREATE ROLE`` (the CI service and
the compose image use a superuser). Everything happens in a throwaway database.

Three things a mock cannot show:

* migration 017 backfills ``agent_checkpoint_history.tenant_id`` from the parent
  checkpoint, then from the snapshot's own document, then falls back to
  ``'default'``;
* under a least-privilege role the new policy hides one tenant's snapshots from
  another, and the maintenance identity still sees all of them;
* :func:`baselith.core.db.rls_posture.probe_rls_posture` reads the real catalogs
  (tenant tables outside the protected list, owner-without-FORCE, pgvector
  tables) and does not report the protected set as unprotected.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

pytestmark = [pytest.mark.integration]

RUNTIME_ROLE = "hist_rls_runtime"


def _conninfo(dbname: str | None = None, user: str | None = None) -> str:
    from baselith.core.config import get_storage_config

    config = get_storage_config()
    credentials = (
        f"{user}:x"
        if user
        else f"{config.db_user}:{config.db_password.get_secret_value()}"
    )
    return (
        f"postgresql://{credentials}@{config.db_host}:{config.db_port}/"
        f"{dbname or config.db_name}"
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
            row = conn.execute("SELECT 1").fetchone()
        return bool(row and row[0] == 1)
    except Exception:
        return False


@pytest.fixture
def scratch_db() -> Iterator[str]:
    if not _real_db():
        pytest.skip("set BASELITH_TEST_REAL_DB=1 and run PostgreSQL")
    import psycopg

    name = f"bl_hist_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(_conninfo(), autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
        conn.execute(f"DROP ROLE IF EXISTS {RUNTIME_ROLE}")
        conn.execute(
            f"CREATE ROLE {RUNTIME_ROLE} LOGIN PASSWORD 'x' "
            "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE"
        )
    try:
        yield name
    finally:
        with psycopg.connect(_conninfo(), autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            conn.execute(f"DROP ROLE IF EXISTS {RUNTIME_ROLE}")


def _alembic(dbname: str, revision: str) -> None:
    script = (
        "import sys\n"
        "from alembic import command\n"
        "from baselith.core.db.migration_config import build_alembic_config\n"
        "command.upgrade(build_alembic_config(), sys.argv[1])\n"
    )
    env = {**os.environ, "DB_NAME": dbname}
    env.pop("DATABASE_URL", None)
    result = subprocess.run(
        [sys.executable, "-c", script, revision],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


def _checkpoint_doc(tenant: str | None) -> str:
    import json

    return json.dumps({"tenant_id": tenant} if tenant else {})


def test_migration_017_backfills_the_tenant(scratch_db: str) -> None:
    import psycopg

    _alembic(scratch_db, "016_webhook_outbox")
    with psycopg.connect(_conninfo(scratch_db), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO agent_checkpoints (run_id, tenant_id, data) "
            "VALUES ('live', 'acme', '{}')"
        )
        for run, doc_tenant in (("live", None), ("orphan", "globex"), ("blank", None)):
            conn.execute(
                "INSERT INTO agent_checkpoint_history (run_id, version, data) "
                "VALUES (%s, 1, %s::jsonb)",
                (run, _checkpoint_doc(doc_tenant)),
            )

    _alembic(scratch_db, "head")

    with psycopg.connect(_conninfo(scratch_db)) as conn:
        rows = dict(
            conn.execute(
                "SELECT run_id, tenant_id FROM agent_checkpoint_history"
            ).fetchall()
        )
    assert rows == {"live": "acme", "orphan": "globex", "blank": "default"}


def test_migration_017_backfills_across_several_batches(scratch_db: str) -> None:
    """More rows than one batch: every range is visited, none twice, none skipped."""
    import importlib.util
    from pathlib import Path

    import psycopg

    # The batch size is the revision's own (it imports nothing from the package).
    revision = (
        Path(__file__).resolve().parents[2]
        / "baselith/core/db/migrations/versions/017_checkpoint_history_tenant.py"
    )
    spec = importlib.util.spec_from_file_location("rev_017_batches", revision)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    runs = module._BATCH_ROWS * 2 + 500
    _alembic(scratch_db, "016_webhook_outbox")
    with psycopg.connect(_conninfo(scratch_db), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO agent_checkpoints (run_id, tenant_id, data) "
            "SELECT 'run-' || lpad(i::text, 6, '0'), 't' || (i %% 3), '{}'::jsonb "
            "FROM generate_series(1, %s) AS i",
            (runs,),
        )
        conn.execute(
            "INSERT INTO agent_checkpoint_history (run_id, version, data) "
            "SELECT 'run-' || lpad(i::text, 6, '0'), v, '{}'::jsonb "
            "FROM generate_series(1, %s) AS i, generate_series(1, 2) AS v",
            (runs,),
        )

    _alembic(scratch_db, "head")

    with psycopg.connect(_conninfo(scratch_db)) as conn:
        wrong = conn.execute(
            "SELECT count(*) FROM agent_checkpoint_history h "
            "JOIN agent_checkpoints c USING (run_id) "
            "WHERE h.tenant_id IS DISTINCT FROM c.tenant_id"
        ).fetchone()
        total = conn.execute("SELECT count(*) FROM agent_checkpoint_history").fetchone()
    assert wrong == (0,)
    assert total == (runs * 2,)


def test_migration_017_rebuilds_an_invalid_index_on_rerun(scratch_db: str) -> None:
    """A concurrent build that failed leaves an INVALID index; the re-run replaces it."""
    import psycopg

    _alembic(scratch_db, "head")
    with psycopg.connect(_conninfo(scratch_db), autocommit=True) as conn:
        conn.execute(
            "UPDATE pg_index SET indisvalid = false "
            "WHERE indexrelid = 'ix_checkpoint_history_tenant'::regclass"
        )
        conn.execute("UPDATE alembic_version SET version_num = '016_webhook_outbox'")

    _alembic(scratch_db, "head")

    with psycopg.connect(_conninfo(scratch_db)) as conn:
        row = conn.execute(
            "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname = 'ix_checkpoint_history_tenant'"
        ).fetchone()
    assert row == (True,)


def test_policy_hides_other_tenants_snapshots_from_a_least_privilege_role(
    scratch_db: str,
) -> None:
    import psycopg

    _alembic(scratch_db, "head")
    with psycopg.connect(_conninfo(scratch_db), autocommit=True) as conn:
        for run, tenant in (("r-acme", "acme"), ("r-globex", "globex")):
            conn.execute(
                "INSERT INTO agent_checkpoint_history "
                "(run_id, version, data, tenant_id) VALUES (%s, 1, '{}', %s)",
                (run, tenant),
            )
        conn.execute(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON agent_checkpoint_history "
            f"TO {RUNTIME_ROLE}"
        )

    def _visible(tenant: str) -> list[str]:
        with psycopg.connect(_conninfo(scratch_db, RUNTIME_ROLE)) as conn:
            conn.execute("SELECT set_config('app.tenant_id', %s, false)", (tenant,))
            return sorted(
                r[0]
                for r in conn.execute(
                    "SELECT run_id FROM agent_checkpoint_history"
                ).fetchall()
            )

    assert _visible("acme") == ["r-acme"]
    assert _visible("globex") == ["r-globex"]
    assert _visible("system") == ["r-acme", "r-globex"]

    with psycopg.connect(_conninfo(scratch_db, RUNTIME_ROLE)) as conn:
        conn.execute("SELECT set_config('app.tenant_id', 'acme', false)")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO agent_checkpoint_history "
                "(run_id, version, data, tenant_id) VALUES ('x', 1, '{}', 'globex')"
            )


async def _probe(dbname: str, user: str | None) -> Any:
    import psycopg

    from baselith.core.db.rls_posture import probe_rls_posture

    async with await psycopg.AsyncConnection.connect(
        _conninfo(dbname, user), autocommit=True
    ) as conn:
        return await probe_rls_posture(conn)


async def test_probe_reads_tenant_tables_outside_the_protected_list(
    scratch_db: str,
) -> None:
    import psycopg

    _alembic(scratch_db, "head")
    with psycopg.connect(_conninfo(scratch_db), autocommit=True) as conn:
        conn.execute("CREATE TABLE plug_open (tenant_id TEXT)")
        conn.execute("CREATE TABLE plug_nopolicy (tenant_id TEXT)")
        conn.execute("ALTER TABLE plug_nopolicy ENABLE ROW LEVEL SECURITY")
        conn.execute("CREATE TABLE plug_covered (tenant_id TEXT)")
        conn.execute("ALTER TABLE plug_covered ENABLE ROW LEVEL SECURITY")
        conn.execute(
            "CREATE POLICY tenant_isolation ON plug_covered "
            "USING (tenant_id = current_setting('app.tenant_id', true))"
        )
        conn.execute("CREATE TABLE plug_unrelated (x INT)")
        conn.execute("CREATE TABLE vs_docs (id TEXT, payload JSONB)")
        conn.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {RUNTIME_ROLE}")

    owner = await _probe(scratch_db, None)
    assert owner.uncovered_tables == ("plug_nopolicy", "plug_open")
    assert owner.owned_extra_tables == ("plug_covered",)
    assert owner.payload_tenant_tables == ("vs_docs",)
    # The protected set (now including the history table) is all present, RLS on.
    assert owner.unprotected_tables == ()
    assert owner.missing_tables == ()
    assert "agent_checkpoint_history" in owner.owned_tables

    runtime = await _probe(scratch_db, RUNTIME_ROLE)
    assert runtime.owned_tables == ()
    assert runtime.owned_extra_tables == ()
    assert runtime.uncovered_tables == ("plug_nopolicy", "plug_open")
    assert runtime.payload_tenant_tables == ("vs_docs",)


def test_subject_erasure_statements_find_and_delete_the_right_rows(
    scratch_db: str,
) -> None:
    """The statements ``RunStateDataProvider`` sends, run against real tables."""
    import json

    import psycopg

    from baselith.core.orchestration import checkpoint_erasure as erasure

    _alembic(scratch_db, "head")

    def _doc(user_key: str | None, user: str | None) -> str:
        inputs: dict[str, Any] = {}
        if user_key == "principal":
            inputs["_principal"] = {"user_id": user}
        elif user_key == "context":
            inputs["user_id"] = user
        return json.dumps({"inputs": inputs})

    runs = [
        ("mine-principal", "acme", "principal", "u1"),
        ("mine-context", "acme", "context", "u1"),
        ("theirs", "acme", "principal", "u2"),
        ("other-tenant", "globex", "principal", "u1"),
        ("anonymous", "acme", None, None),
    ]
    with psycopg.connect(_conninfo(scratch_db), autocommit=True) as conn:
        for run_id, tenant, key, user in runs:
            doc = _doc(key, user)
            conn.execute(
                "INSERT INTO agent_checkpoints (run_id, tenant_id, data) "
                "VALUES (%s, %s, %s::jsonb)",
                (run_id, tenant, doc),
            )
            conn.execute(
                "INSERT INTO agent_checkpoint_history "
                "(run_id, version, data, tenant_id) VALUES (%s, 1, %s::jsonb, %s)",
                (run_id, doc, tenant),
            )
            conn.execute(
                "INSERT INTO tool_invocations (key, run_id, tool, tenant_id) "
                "VALUES (%s, %s, 't', %s)",
                (f"k-{run_id}", run_id, tenant),
            )

        found = sorted(
            r[0] for r in conn.execute(erasure._FIND, ("acme", "u1", "u1")).fetchall()
        )
        assert found == ["mine-context", "mine-principal"]

        conn.execute(erasure._DELETE_LEDGER, ("acme", found))
        conn.execute(erasure._DELETE_HISTORY, (found,))
        conn.execute(erasure._DELETE_RUNS, ("acme", found))

        left = {
            table: sorted(r[0] for r in conn.execute(sql).fetchall())
            for table, sql in {
                "runs": "SELECT run_id FROM agent_checkpoints",
                "history": "SELECT run_id FROM agent_checkpoint_history",
                "ledger": "SELECT run_id FROM tool_invocations",
            }.items()
        }
    survivors = ["anonymous", "other-tenant", "theirs"]
    assert left == {"runs": survivors, "history": survivors, "ledger": survivors}


def test_the_store_statements_write_the_tenant_into_history(scratch_db: str) -> None:
    """The statements ``PostgresCheckpointStore`` sends, against the real table."""
    import psycopg

    from baselith.core.orchestration.checkpoint_postgres_sql import (
        _HISTORY_INSERT,
        _HISTORY_SNAPSHOT_FROM_LIVE,
    )

    _alembic(scratch_db, "head")
    with psycopg.connect(_conninfo(scratch_db), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO agent_checkpoints (run_id, tenant_id, version, data) "
            "VALUES ('live', 'acme', 2, '{\"step\": 3}')"
        )
        conn.execute(_HISTORY_SNAPSHOT_FROM_LIVE, ("live",))
        conn.execute(_HISTORY_INSERT, ("full", 1, "running", 0, "{}", "globex"))
        rows = dict(
            conn.execute(
                "SELECT run_id, tenant_id FROM agent_checkpoint_history"
            ).fetchall()
        )
    assert rows == {"live": "acme", "full": "globex"}
