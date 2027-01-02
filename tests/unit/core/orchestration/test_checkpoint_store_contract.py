"""One persistence contract, three backends: memory, SQLite, PostgreSQL.

Each backend used to persist a different subset of the run on a step save:
Postgres and memory patched only the step bookkeeping and dropped
``plugin_data`` and the budget, SQLite rewrote everything. A crash therefore
recovered a different run depending on the backend. These cases drive the
three stores through the same steps, "crash" (drop every in-process object and
read the run back — a fresh store instance on the same file/database for the
durable backends), and require the identical recovered state.

The same parametrization pins the concurrency contract: compare-and-swap on
``version`` and the per-run lease.

The Postgres case runs only against a real server, with the real-database
opt-in (see ``tests/integration/test_tool_ledger_postgres.py``)::

    BASELITH_TEST_REAL_DB=1 python -m pytest tests/unit/core/orchestration/test_checkpoint_store_contract.py

``_checkpoint_postgres_backend`` builds the pre-upgrade table in a throwaway
schema and applies the migrations that added columns to it, so the migrations
and the store are tested together. The CI
``integration_test`` job runs it with a Postgres service and
``BASELITH_TEST_INTEGRATION_STRICT=1``, under which a missing database fails
the case instead of skipping it (this module sits outside
``tests/integration/``, whose conftest does the same for its own files).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from baselith.core.orchestration.checkpoint import (
    STATUS_COMPLETED,
    STATUS_NOT_STARTED,
    STATUS_RUNNING,
    Checkpoint,
    CheckpointConflictError,
    CheckpointLeaseHeldError,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_history import list_runs
from baselith.core.orchestration.checkpoint_sqlite import SQLiteCheckpointStore
from baselith.core.orchestration.limits import LoopBudget
from tests.unit.core.orchestration._checkpoint_postgres_backend import postgres_backend
from tests.unit.core.orchestration._fork_scenario import Died, forked, sweep

pytestmark = [pytest.mark.unit, pytest.mark.contract]


@pytest.fixture(params=["memory", "sqlite", "postgres"])
def open_store(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[], Any]]:
    """A factory for the backend under test; each call is a "new process".

    Memory has no second process to survive into, so its "new instance" is
    the same object — what it must still get right is persisting the full
    state on every step save.
    """
    if request.param == "memory":
        shared = InMemoryCheckpointStore(history_enabled=True)
        yield lambda: shared
    elif request.param == "sqlite":
        path = tmp_path / "checkpoints.db"
        opened: list[SQLiteCheckpointStore] = []

        def _open() -> SQLiteCheckpointStore:
            opened.append(SQLiteCheckpointStore(path, history_enabled=True))
            return opened[-1]

        yield _open
        for store in opened:
            store.close()
    else:
        with postgres_backend(monkeypatch) as store_cls:
            yield lambda: store_cls(history_enabled=True)


def _normalized(checkpoint: Checkpoint) -> dict[str, Any]:
    state = checkpoint.to_dict()
    # Wall-clock fields differ by construction; ``at`` is per step.
    for key in ("created_at", "updated_at"):
        state.pop(key)
    for entry in state["steps"].values():
        entry.pop("at", None)
    return state


async def _drive_a_run(store: Any, run_id: str) -> dict[str, Any]:
    """Three steps that also move budget, plugin data and inputs."""
    budget = LoopBudget()
    checkpoint = Checkpoint(
        run_id=run_id,
        tenant_id="acme",
        query="q",
        inputs={"strategy": "react", "history_text": "earlier turn"},
    )
    await store.save(checkpoint)
    manager = CheckpointManager(store, checkpoint, budget=budget)
    checkpoint.intent = "complex_reasoning"
    for n in range(3):
        budget.tick()
        budget.record_tool_call()
        budget.record_tokens(100)
        checkpoint.plugin_data[f"scratch_{n}"] = {"seen": n}

        async def _tool(n: int = n) -> dict[str, int]:
            return {"value": n}

        await manager.run_step("lookup", {"n": n}, _tool)
    return _normalized(checkpoint)


async def test_a_step_save_persists_everything_a_crash_must_recover(open_store):
    run_id = f"contract-{uuid.uuid4().hex[:8]}"
    expected = await _drive_a_run(open_store(), run_id)

    recovered = await open_store().load(run_id)  # the "restarted process"

    assert recovered is not None
    assert _normalized(recovered) == expected
    # The fields the old step save dropped, spelled out.
    assert recovered.plugin_data == {f"scratch_{n}": {"seen": n} for n in range(3)}
    assert recovered.budget["iterations"] == 3
    assert recovered.budget["tool_calls"] == 3
    assert recovered.budget["tokens"] == 300
    assert recovered.intent == "complex_reasoning"
    assert recovered.inputs == {"strategy": "react", "history_text": "earlier turn"}
    assert recovered.step == 3 and len(recovered.trajectory) == 3


async def test_a_stale_copy_cannot_overwrite_newer_state(open_store):
    store = open_store()
    run_id = f"cas-{uuid.uuid4().hex[:8]}"
    await store.save(Checkpoint(run_id=run_id, query="q"))
    mine = await store.load(run_id)
    theirs = await store.load(run_id)
    assert mine is not None and theirs is not None

    theirs.plugin_data["winner"] = "theirs"
    await store.save(theirs)

    mine.plugin_data["winner"] = "mine"
    with pytest.raises(CheckpointConflictError):
        await store.save(mine)

    async def _tool() -> str:
        return "side effect"

    with pytest.raises(CheckpointConflictError):
        await CheckpointManager(store, mine).run_step("t", {}, _tool)

    stored = await open_store().load(run_id)
    assert stored is not None and stored.plugin_data == {"winner": "theirs"}
    assert stored.steps == {}


async def test_a_fresh_copy_of_an_existing_run_is_refused(open_store):
    store = open_store()
    run_id = f"fresh-{uuid.uuid4().hex[:8]}"
    await store.save(Checkpoint(run_id=run_id, query="first"))
    with pytest.raises(CheckpointConflictError):
        await store.save(Checkpoint(run_id=run_id, query="second"))
    stored = await store.load(run_id)
    assert stored is not None and stored.query == "first"


async def test_the_lease_admits_one_owner_at_a_time(open_store):
    store = open_store()
    run_id = f"lease-{uuid.uuid4().hex[:8]}"
    assert await store.claim("missing-run", "a", 30.0) is None
    await store.save(Checkpoint(run_id=run_id, query="q"))

    claimed = await store.claim(run_id, "worker-a", 30.0)
    assert claimed is not None and claimed.owner == "worker-a"
    with pytest.raises(CheckpointLeaseHeldError) as held:
        await open_store().claim(run_id, "worker-b", 30.0)
    assert held.value.owner == "worker-a"

    # Re-claiming one's own lease is a renewal, not a takeover.
    again = await store.claim(run_id, "worker-a", 30.0)
    assert again is not None and again.version == claimed.version

    assert await store.renew_lease(run_id, "worker-b", 30.0) is False
    assert await store.renew_lease(run_id, "worker-a", 30.0) is True

    await store.release_lease(run_id, "worker-b")  # not theirs: no effect
    assert (await store.load(run_id)).owner == "worker-a"
    await store.release_lease(run_id, "worker-a")
    released = await store.load(run_id)
    assert released.owner is None and released.lease_expires_at is None
    assert (await store.claim(run_id, "worker-b", 30.0)).owner == "worker-b"


async def test_an_expired_lease_is_taken_over_and_fences_the_old_owner(open_store):
    store = open_store()
    run_id = f"fence-{uuid.uuid4().hex[:8]}"
    await store.save(Checkpoint(run_id=run_id, query="q"))
    old = await store.claim(run_id, "worker-a", 30.0, now=time.time() - 60)
    assert old is not None

    new = await open_store().claim(run_id, "worker-b", 30.0)
    assert new is not None and new.owner == "worker-b"
    assert new.version == old.version + 1

    # The previous owner wakes up and tries to record a step: refused.
    old.plugin_data["late"] = True
    with pytest.raises(CheckpointConflictError):
        await store.save(old)
    assert await store.renew_lease(run_id, "worker-a", 30.0) is False

    stored = await store.load(run_id)
    assert stored is not None
    assert stored.owner == "worker-b" and "late" not in stored.plugin_data
    assert stored.status == STATUS_RUNNING


async def test_a_reloaded_copy_cannot_write_over_another_owner(open_store):
    """Version alone is not the fence: a replica that lost its lease and
    reloads the row (so its version is current) must still not write over the
    new owner's run, nor take it back by writing its own name."""
    store = open_store()
    run_id = f"refence-{uuid.uuid4().hex[:8]}"
    await store.save(Checkpoint(run_id=run_id, query="q"))
    assert await store.claim(run_id, "worker-a", 30.0, now=time.time() - 60)
    assert await open_store().claim(run_id, "worker-b", 30.0)

    reloaded = await store.load(run_id)
    assert reloaded is not None and reloaded.owner == "worker-b"
    reloaded.owner = "worker-a"
    reloaded.plugin_data["hijack"] = True
    with pytest.raises(CheckpointConflictError):
        await store.save(reloaded)

    # A step save takes the same fence.
    reloaded = await store.load(run_id)
    assert reloaded is not None
    reloaded.owner = "worker-a"
    with pytest.raises(CheckpointConflictError):
        await store.save_step(reloaded, "k", {"result": 1}, {"tool": "t", "args": {}})

    # Without any owner, a writer cannot touch an owned run either.
    reloaded = await store.load(run_id)
    assert reloaded is not None
    reloaded.owner = None
    with pytest.raises(CheckpointConflictError):
        await store.save(reloaded)

    stored = await store.load(run_id)
    assert stored is not None
    assert stored.owner == "worker-b" and "hijack" not in stored.plugin_data


async def test_the_owner_still_writes_and_an_unowned_run_stays_writable(open_store):
    store = open_store()
    run_id = f"owned-{uuid.uuid4().hex[:8]}"
    await store.save(Checkpoint(run_id=run_id, query="q"))
    mine = await store.claim(run_id, "worker-a", 30.0)
    assert mine is not None
    mine.plugin_data["ok"] = 1
    await store.save(mine)

    await store.release_lease(run_id, "worker-a")
    free = await store.load(run_id)
    assert free is not None and free.owner is None
    free.plugin_data["after_release"] = 2
    await store.save(free)
    stored = await store.load(run_id)
    assert stored is not None and stored.plugin_data["after_release"] == 2


async def test_a_stale_manager_that_reloads_the_run_is_still_fenced(open_store):
    """The realistic bypass: a reloaded copy carries the *new* owner's name.

    The store fences on the owner the document names, so the manager stamps
    its own identity on every write; a manager that lost its lease cannot
    pass the fence just by reloading the run.
    """
    store = open_store()
    run_id = f"stale-mgr-{uuid.uuid4().hex[:8]}"
    await store.save(Checkpoint(run_id=run_id, query="q"))
    claimed = await store.claim(run_id, "worker-a", 30.0, now=time.time() - 60)
    assert claimed is not None
    manager = CheckpointManager(store, claimed, owner="worker-a", lease_seconds=30.0)
    assert await open_store().claim(run_id, "worker-b", 30.0)

    reloaded = await store.load(run_id)
    assert reloaded is not None and reloaded.owner == "worker-b"
    manager.checkpoint = reloaded  # what a naive "refresh and retry" would do

    async def _tool() -> dict[str, int]:
        return {"value": 1}

    with pytest.raises(CheckpointConflictError):
        await manager.run_step("lookup", {"n": 1}, _tool)

    stored = await store.load(run_id)
    assert stored is not None
    assert stored.owner == "worker-b" and not stored.steps


# --------------------------------------------------------------------------- #
# The count of resumptions without progress
# --------------------------------------------------------------------------- #


async def test_a_recovery_claim_counts_and_a_plain_claim_does_not(open_store):
    store = open_store()
    run_id = f"count-{uuid.uuid4().hex[:8]}"
    assert await store.claim_resume("missing-run", "a", 30.0) is None
    await store.save(Checkpoint(run_id=run_id, query="q"))

    first = await store.claim_resume(run_id, "sweep-a", 30.0)
    assert (first.owner, first.resume_attempts) == ("sweep-a", 1)
    # The attempt adopts the lease it was handed: same owner, nothing counted.
    assert (await store.claim(run_id, "sweep-a", 30.0)).resume_attempts == 1
    # Refused: another owner is alive, so nothing was re-entered.
    with pytest.raises(CheckpointLeaseHeldError):
        await open_store().claim_resume(run_id, "sweep-b", 30.0)
    assert (await open_store().load(run_id)).resume_attempts == 1

    await store.release_lease(run_id, "sweep-a")
    assert (await open_store().claim(run_id, "somebody", 30.0)).resume_attempts == 1
    await store.release_lease(run_id, "somebody")
    assert (await store.claim_resume(run_id, "sweep-c", 30.0)).resume_attempts == 2


async def test_racing_recovery_claims_count_once(open_store):
    store = open_store()
    run_id = f"race-{uuid.uuid4().hex[:8]}"
    await store.save(Checkpoint(run_id=run_id, query="q"))

    outcomes = await asyncio.gather(
        *(store.claim_resume(run_id, f"sweep-{n}", 30.0) for n in range(5)),
        return_exceptions=True,
    )

    won = [o for o in outcomes if isinstance(o, Checkpoint)]
    assert len(won) == 1 and won[0].resume_attempts == 1
    assert all(
        isinstance(o, CheckpointLeaseHeldError) for o in outcomes if o is not won[0]
    )
    assert (await store.load(run_id)).resume_attempts == 1


async def test_a_cancelled_recovery_claim_gives_the_count_and_the_lease_back(
    open_store,
):
    store = open_store()
    run_id = f"cancel-{uuid.uuid4().hex[:8]}"
    await store.save(Checkpoint(run_id=run_id, query="q"))
    before = await store.load(run_id)
    await store.claim_resume(run_id, "sweep-a", 30.0)

    await store.cancel_resume(run_id, "sweep-b")  # not theirs: no effect
    assert (await store.load(run_id)).resume_attempts == 1
    await store.cancel_resume(run_id, "sweep-a")

    after = await open_store().load(run_id)
    assert after.resume_attempts == 0
    assert after.owner is None and after.lease_expires_at is None
    assert after.updated_at == before.updated_at, "a cancelled claim is not progress"


async def test_a_new_step_puts_the_count_back_to_zero_and_a_replay_does_not(
    open_store,
):
    store = open_store()
    run_id = f"progress-{uuid.uuid4().hex[:8]}"
    await store.save(Checkpoint(run_id=run_id, query="q"))

    async def _tool() -> str:
        return "done"

    claimed = await store.claim_resume(run_id, "sweep-a", 30.0)
    await CheckpointManager(store, claimed, owner="sweep-a").run_step("t", {}, _tool)
    await store.release_lease(run_id, "sweep-a")
    assert (await open_store().load(run_id)).resume_attempts == 0

    claimed = await store.claim_resume(run_id, "sweep-b", 30.0)
    manager = CheckpointManager(store, claimed, owner="sweep-b")
    await manager.run_step("t", {}, _tool)  # recorded already: replayed
    claimed.plugin_data["note"] = "a full save keeps the count"
    await store.save(claimed)
    assert (await open_store().load(run_id)).resume_attempts == 1


async def test_a_checkpoint_written_before_the_count_existed_loads_with_zero(
    open_store,
):
    store = open_store()
    run_id = f"old-{uuid.uuid4().hex[:8]}"

    class _Older(Checkpoint):
        def to_dict(self) -> dict[str, Any]:
            document = super().to_dict()
            del document["resume_attempts"]
            return document

    await store.save(_Older(run_id=run_id, query="q"))

    assert (await open_store().load(run_id)).resume_attempts == 0
    assert (await store.claim_resume(run_id, "sweep", 30.0)).resume_attempts == 1


async def test_recovery_leaves_a_fork_alone_until_someone_resumes_it(open_store):
    store = open_store()
    orchestrator, payer, fork = await forked(store)

    for _ in range(3):
        await sweep(orchestrator, open_store())

    assert (await open_store().load(fork)).status == STATUS_NOT_STARTED
    assert fork not in await store.list_resumable()
    waiting = await list_runs(store, status=STATUS_NOT_STARTED)
    assert [run["run_id"] for run in waiting] == [fork]
    assert payer.attempts == [] and payer.paid == 1

    result = await orchestrator.process("pay", run_id=fork, resume=True)

    assert result["response"] == "done"
    assert payer.attempts == [fork] and payer.paid == 2
    assert (await open_store().load(fork)).status == STATUS_COMPLETED


async def test_racing_resumes_start_a_fork_once(open_store):
    store = open_store()
    orchestrator, payer, fork = await forked(store)
    payer.before = lambda: asyncio.sleep(0.3)  # hold the run while the others try

    outcomes = await asyncio.gather(
        *(orchestrator.process("pay", run_id=fork, resume=True) for _ in range(4)),
        return_exceptions=True,
    )

    refused = [o for o in outcomes if isinstance(o, CheckpointLeaseHeldError)]
    assert len(refused) == 3
    assert payer.attempts == [fork] and payer.paid == 2


async def test_a_fork_that_was_resumed_and_crashed_is_recovered(open_store):
    """Killed before its first step is saved: the start itself is what is on disk."""
    store = open_store()
    orchestrator, payer, fork = await forked(store)

    async def _die() -> None:
        raise Died

    payer.before = _die
    with pytest.raises(Died):
        await orchestrator.process("pay", run_id=fork, resume=True)
    assert (await open_store().load(fork)).status == STATUS_RUNNING

    payer.before = None
    await sweep(orchestrator, open_store())

    assert payer.attempts == [fork, fork] and payer.paid == 2
    assert (await open_store().load(fork)).status == STATUS_COMPLETED
