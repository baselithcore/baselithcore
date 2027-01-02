"""Migrators that start together, and code older than the database it finds.

Two situations every deployment meets sooner or later, on a real PostgreSQL:

- several processes migrate at once (``WEB_CONCURRENCY`` workers, two replicas,
  ``baselith db migrate`` while the API boots). One does the work, the others
  wait, and all of them succeed. A waiter that blocks *inside* a statement
  makes the leader's ``CREATE INDEX CONCURRENTLY`` wait for it and fail.
- the code is rolled back and the schema is not. The older package finds a
  revision it does not ship: it must start and leave the schema alone. A
  revision that no later release can have written is refused.

Runs only with ``BASELITH_TEST_REAL_DB=1`` and a reachable PostgreSQL.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator

import pytest

from tests.integration.test_migration_upgrade import (
    _alembic,
    _conninfo,
    _real_db,
    _schema,
    _scratch_db,
)

pytestmark = [pytest.mark.integration]


@pytest.fixture
def scratch_db() -> Iterator[str]:
    if not _real_db():
        pytest.skip("set BASELITH_TEST_REAL_DB=1 and run PostgreSQL")
    yield from _scratch_db()


def _spawn(dbname: str, *argv: str) -> subprocess.Popen[str]:
    env = {
        **os.environ,
        "DB_NAME": dbname,
        "POSTGRES_ENABLED": "true",
        "DB_MIGRATIONS_ON_STARTUP": "true",
    }
    env.pop("DATABASE_URL", None)
    return subprocess.Popen(
        [sys.executable, *argv],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _finish(process: subprocess.Popen[str]) -> tuple[int, str]:
    output, _ = process.communicate(timeout=100)
    return process.returncode, output


def _revision(dbname: str) -> str:
    import psycopg

    with psycopg.connect(_conninfo(dbname)) as conn:
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    assert row is not None
    return str(row[0])


def _stamp(dbname: str, revision: str) -> None:
    import psycopg

    with psycopg.connect(_conninfo(dbname)) as conn:
        conn.execute("UPDATE alembic_version SET version_num = %s", (revision,))


@pytest.mark.parametrize("start", [None, "021_drop_feedback_query_idx"])
def test_four_migrators_at_once_all_succeed(scratch_db: str, start: str | None) -> None:
    import psycopg

    from baselith.core.db.migration_config import migration_heads

    if start is not None:
        _alembic(scratch_db, ("upgrade", start))

    running = [_spawn(scratch_db, "-m", "baselith.core.db.migrate") for _ in range(4)]
    results = [_finish(process) for process in running]

    assert [code for code, _ in results] == [0, 0, 0, 0], results
    assert (_revision(scratch_db),) == migration_heads()
    with psycopg.connect(_conninfo(scratch_db)) as conn:
        invalid = conn.execute(
            "SELECT indexrelid::regclass::text FROM pg_index WHERE NOT indisvalid"
        ).fetchall()
    assert invalid == []


_STARTUP = (
    "import asyncio\n"
    "from baselith.core.bootstrap.lazy_init import initialize_postgres\n"
    "asyncio.run(initialize_postgres())\n"
)


def test_older_code_starts_on_a_newer_schema_and_leaves_it_alone(
    scratch_db: str,
) -> None:
    _alembic(scratch_db, ("upgrade", "head"))
    _stamp(scratch_db, "999_from_a_later_release")
    before = _schema(scratch_db)

    for argv in (["-m", "baselith.core.db.migrate"], ["-c", _STARTUP]):
        code, output = _finish(_spawn(scratch_db, *argv))
        assert code == 0, output
        assert "database_schema_newer_than_package" in output
        assert "999_from_a_later_release" in output

    assert _schema(scratch_db) == before
    assert _revision(scratch_db) == "999_from_a_later_release"


@pytest.mark.parametrize("revision", ["deadbeef1234", "022_not_ours"])
def test_a_revision_nobody_can_place_is_refused(scratch_db: str, revision: str) -> None:
    _alembic(scratch_db, ("upgrade", "head"))
    _stamp(scratch_db, revision)

    for argv in (["-m", "baselith.core.db.migrate"], ["-c", _STARTUP]):
        code, output = _finish(_spawn(scratch_db, *argv))
        assert code != 0, output
        assert "database_schema_revision_unknown" in output
