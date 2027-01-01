"""Chaos: a process killed while its payment is in the air pays once.

:mod:`tests.chaos.test_durable_process_kill` covers a handler that writes its own
durable steps. This is the shape most handlers have: they build an ``Agent`` and
run it. The process dies after the tool's effect landed and before its answer
came back, a second process resumes the request, and the card must have been
charged once, with the call left for a person to settle.

Needs a real server (see ``tests/integration/test_tool_ledger_postgres.py``)::

    BASELITH_TEST_REAL_DB=1 python -m pytest tests/chaos/test_effect_process_kill.py --no-cov
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.chaos import test_durable_process_kill as kill
from tests.chaos._durable_worker import cursor_factory
from tests.chaos._effect_worker import CHARGE, LEDGER_DDL

pytestmark = [pytest.mark.chaos, pytest.mark.integration]

schema = kill.schema


@pytest.fixture
def start(tmp_path: Path, schema: str) -> Iterator[Any]:
    """Start ``_effect_worker`` processes; none outlives the test."""
    import psycopg

    from tests.integration.test_tool_ledger_postgres import _conninfo

    with psycopg.connect(_conninfo(), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(f"SET search_path TO {schema}")
        cur.execute(LEDGER_DDL)
    workers: list[kill.Worker] = []

    def _start(mode: str, run_id: str) -> kill.Worker:
        workdir = tmp_path / mode
        workdir.mkdir()
        log = workdir / "worker.log"
        env = {
            **os.environ,
            "ORCHESTRATOR_CHECKPOINT_LEASE_SECONDS": str(kill.LEASE_SECONDS),
            "ORCHESTRATOR_TOOL_LEDGER": "postgres",
            "POSTGRES_ENABLED": "true",
        }
        argv = [
            sys.executable,
            "-m",
            "tests.chaos._effect_worker",
            f"--mode={mode}",
            f"--schema={schema}",
            f"--run-id={run_id}",
            f"--workdir={workdir}",
            f"--timeout={kill.DEADLINE_SECONDS}",
        ]
        with log.open("wb") as sink:
            proc = subprocess.Popen(  # list argv, no shell
                argv, cwd=kill.REPO_ROOT, env=env, stdout=sink, stderr=sink
            )
        worker = kill.Worker(proc, workdir, log)
        workers.append(worker)
        return worker

    yield _start
    for worker in workers:
        if worker.proc.poll() is None:
            worker.proc.kill()
            worker.proc.wait(timeout=kill.DEADLINE_SECONDS)


async def test_a_process_killed_while_charging_charges_once(
    start: Any, schema: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = f"chaos-pay-{uuid.uuid4().hex[:10]}"
    dead = start("start", run_id)
    await dead.ready()
    assert kill._side_effects(schema, run_id) == [(CHARGE, dead.pid)]
    dead.kill()

    report = start("resume", run_id).result()
    assert report["effects"] == [], "the resumed run never repeats the charge"
    assert kill._side_effects(schema, run_id) == [(CHARGE, dead.pid)]
    assert "not re-executed" in report["told"], "the model is told why"

    # What ``baselith ledger list`` shows: one question, for a person.
    monkeypatch.setattr(
        "baselith.core.orchestration.idempotency_postgres.get_async_cursor",
        cursor_factory(schema),
    )
    from baselith.core.orchestration.idempotency_postgres import PostgresToolLedger

    (left,) = await PostgresToolLedger().list_unresolved()
    assert (left.tool, left.status) == (CHARGE, "unknown")
