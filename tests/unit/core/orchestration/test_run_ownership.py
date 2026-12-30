"""Whose run is it: ``run_started_by`` and a cancel bound to an owner.

The rule reads the principal the server recorded when the run started, and
everything it cannot prove is a refusal that looks like an unknown run.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.auth.principal import AgentPrincipal
from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    STATUS_FAILED,
    Checkpoint,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.checkpoint_principal import (
    PRINCIPAL_KEY,
    run_started_by,
)
from baselith.core.orchestration.run_cancel import (
    RunNotFoundError,
    RunNotOwnedError,
    cancel_run,
)

pytestmark = [pytest.mark.unit]

ALICE = AgentPrincipal(user_id="alice", tenant_id="t1")
ALICE_BOT = AgentPrincipal(
    user_id="alice", tenant_id="t1", client_id="bot", scopes=frozenset({"chat:write"})
)


def _run(
    starter: AgentPrincipal | None, *, tenant_id: str | None = "t1", **inputs: Any
) -> Checkpoint:
    if starter is not None:
        inputs[PRINCIPAL_KEY] = starter.to_dict()
    return Checkpoint(run_id="r", query="q", tenant_id=tenant_id, inputs=inputs)


@pytest.mark.parametrize(
    ("starter", "caller", "owned"),
    [
        (ALICE, ALICE, True),
        (ALICE, AgentPrincipal(user_id="bob", tenant_id="t1"), False),
        (ALICE, AgentPrincipal(user_id="alice", tenant_id="t2"), False),
        (ALICE, AgentPrincipal(user_id="alice"), False),
        (ALICE, AgentPrincipal(tenant_id="t1"), False),
        (ALICE, None, False),
        (AgentPrincipal(tenant_id="t1"), AgentPrincipal(tenant_id="t1"), False),
        (None, ALICE, False),
        # An agent owns what it started, not what its user started directly …
        (ALICE_BOT, ALICE_BOT, True),
        (ALICE, ALICE_BOT, False),
        (
            ALICE_BOT,
            AgentPrincipal(
                user_id="alice", tenant_id="t1", client_id="x", scopes=frozenset()
            ),
            False,
        ),
        # … and two delegations that name no client prove nothing.
        (
            AgentPrincipal(user_id="alice", tenant_id="t1", scopes=frozenset()),
            AgentPrincipal(user_id="alice", tenant_id="t1", scopes=frozenset()),
            False,
        ),
        # The user it acts for owns the run its agent started.
        (ALICE_BOT, ALICE, True),
    ],
)
def test_only_the_identity_that_started_the_run_owns_it(starter, caller, owned) -> None:
    assert run_started_by(_run(starter), caller) is owned


def test_a_user_id_the_context_supplied_is_not_ownership() -> None:
    run = _run(AgentPrincipal(user_id="bob", tenant_id="t1"), user_id="alice")
    assert run_started_by(run, ALICE) is False
    assert run_started_by(_run(None, user_id="alice"), ALICE) is False


def test_the_tenant_of_the_checkpoint_must_agree() -> None:
    assert run_started_by(_run(ALICE, tenant_id="t2"), ALICE) is False
    assert run_started_by(_run(ALICE, tenant_id=None), ALICE) is True
    # A checkpoint that names no tenant still has the one its starter recorded.
    elsewhere = AgentPrincipal(user_id="alice", tenant_id="t2")
    assert run_started_by(_run(ALICE, tenant_id=None), elsewhere) is False


@pytest.mark.parametrize("record", ["alice", ["alice"], {}, {"user_id": 7}])
def test_an_unreadable_record_owns_nothing(record: object) -> None:
    run = Checkpoint(run_id="r", query="q", inputs={PRINCIPAL_KEY: record})
    assert run_started_by(run, AgentPrincipal(user_id="alice")) is False


@pytest.fixture
def audit(monkeypatch) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []

    class _Recorder:
        async def log(self, event_type: Any, **kwargs: Any) -> None:
            records.append(kwargs)

    monkeypatch.setattr(
        "baselith.core.observability.audit.get_audit_logger", lambda: _Recorder()
    )
    return records


async def _paused(store: InMemoryCheckpointStore, starter: AgentPrincipal) -> None:
    run = _run(starter)
    await store.save(run)
    run.status = STATUS_AWAITING_APPROVAL
    await store.save(run)


async def test_a_refused_cancel_changes_nothing_and_says_nothing(audit) -> None:
    store = InMemoryCheckpointStore()
    await _paused(store, ALICE)
    mallory = AgentPrincipal(user_id="mallory", tenant_id="t2")
    with pytest.raises(RunNotFoundError):
        await cancel_run(store, "r", principal="mallory", owner=mallory)
    kept = await store.load("r")
    assert kept is not None and kept.status == STATUS_AWAITING_APPROVAL
    (record,) = audit
    assert record["success"] is False
    assert record["details"]["outcome"] == RunNotOwnedError.__name__
    # The owner's tenant and the run's state stay out of the caller's trail.
    assert record["tenant_id"] is None
    assert "previous_status" not in record["details"]


async def test_the_owner_cancels_and_an_agent_is_named(audit) -> None:
    store = InMemoryCheckpointStore()
    await _paused(store, ALICE_BOT)
    result = await cancel_run(store, "r", principal="alice", owner=ALICE_BOT)
    assert result.status == "cancelled"
    ended = await store.load("r")
    assert ended is not None and ended.status == STATUS_FAILED
    assert audit[0]["details"]["client_id"] == "bot"
    assert audit[0]["tenant_id"] == "t1"


async def test_ownership_is_checked_on_every_read(audit) -> None:
    """The write lost a race and the re-read finds somebody else's run."""

    class _Swapped(InMemoryCheckpointStore):
        reads = 0

        async def load(self, run_id: str) -> Checkpoint | None:
            self.reads += 1
            run = _run(ALICE if self.reads == 1 else AgentPrincipal(user_id="bob"))
            run.status = STATUS_AWAITING_APPROVAL
            return run

        async def save(self, checkpoint: Checkpoint) -> None:
            raise CheckpointConflictError("r", 1)

    with pytest.raises(RunNotOwnedError):
        await cancel_run(_Swapped(), "r", principal="alice", owner=ALICE)
