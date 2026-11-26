"""A recorded decision answers the pending request the reviewer saw, and only it.

``record_approval_decision`` used to overwrite whatever slot it found: a
double click or a stale tab approved a later, different pending call of the
same run. A caller can now bind the decision to the request (``expected_tool``
/ ``expected_digest``), refuse to overwrite one already decided
(``allow_overwrite=False``) and learn why nothing was recorded
(``reason_out``). The check and the write are one compare-and-set on the
store's ``version``: of two concurrent decisions exactly one wins.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    Checkpoint,
    InMemoryCheckpointStore,
    record_approval_decision,
)
from baselith.core.orchestration.checkpoint_approval_match import new_pending_request
from baselith.core.orchestration.checkpoint_approvals import (
    DECISION_ALREADY_DECIDED,
    DECISION_MISMATCH,
    DECISION_NO_PENDING,
)
from tests.unit.core.orchestration import test_checkpoint_store_contract as _contract

pytestmark = [pytest.mark.unit]

#: Memory and SQLite always; Postgres with ``BASELITH_TEST_REAL_DB=1``.
open_store = _contract.open_store

_DIGEST = "d" * 64


def _paused(run_id: str, *, tool: str = "send", digest: str | None = _DIGEST) -> Any:
    return Checkpoint(
        run_id=run_id,
        tenant_id="acme",
        query="q",
        status=STATUS_AWAITING_APPROVAL,
        pending_approval=new_pending_request(
            tool, "external_side_effect", digest, None, scope="", occurrence=0
        ),
    )


async def _decision(store: Any, run_id: str) -> dict[str, Any] | None:
    checkpoint = await store.load(run_id)
    assert checkpoint is not None
    decision = checkpoint.pending_approval.get("decision")
    return decision if isinstance(decision, dict) else None


async def test_a_matching_binding_records(open_store: Callable[[], Any]) -> None:
    store = open_store()
    await store.save(_paused("r1"))
    reasons: list[str] = []
    assert await record_approval_decision(
        store,
        "r1",
        True,
        approver="rev",
        expected_tool="send",
        expected_digest=_DIGEST,
        allow_overwrite=False,
        reason_out=reasons,
    )
    assert reasons == []
    decision = await _decision(open_store(), "r1")
    assert decision is not None and decision["approved"] is True


@pytest.mark.parametrize(
    "binding",
    [
        {"expected_tool": "other_tool"},
        {"expected_digest": "e" * 64},
        {"expected_tool": "other_tool", "expected_digest": _DIGEST},
        {"expected_tool": "send", "expected_digest": "e" * 64},
    ],
)
async def test_a_mismatch_is_refused(
    open_store: Callable[[], Any], binding: dict[str, Any]
) -> None:
    store = open_store()
    await store.save(_paused("r1"))
    reasons: list[str] = []
    recorded = await record_approval_decision(
        store, "r1", True, approver="rev", reason_out=reasons, **binding
    )
    assert recorded is False
    assert reasons == [DECISION_MISMATCH]
    assert await _decision(open_store(), "r1") is None


async def test_a_request_without_digest_matches_only_no_expected_digest() -> None:
    store = InMemoryCheckpointStore()
    await store.save(_paused("r1", digest=None))
    reasons: list[str] = []
    assert not await record_approval_decision(
        store, "r1", True, approver="rev", expected_digest=_DIGEST, reason_out=reasons
    )
    assert reasons == [DECISION_MISMATCH]
    assert await record_approval_decision(
        store, "r1", True, approver="rev", expected_tool="send", expected_digest=None
    )


async def test_an_already_decided_slot_is_refused_without_overwrite(
    open_store: Callable[[], Any],
) -> None:
    store = open_store()
    await store.save(_paused("r1"))
    assert await record_approval_decision(store, "r1", False, approver="first")
    reasons: list[str] = []
    recorded = await record_approval_decision(
        open_store(),
        "r1",
        True,
        approver="second",
        allow_overwrite=False,
        reason_out=reasons,
    )
    assert recorded is False
    assert reasons == [DECISION_ALREADY_DECIDED]
    decision = await _decision(open_store(), "r1")
    assert decision is not None
    assert decision["approver"] == "first" and decision["approved"] is False


async def test_by_default_a_decision_still_overwrites() -> None:
    store = InMemoryCheckpointStore()
    await store.save(_paused("r1"))
    assert await record_approval_decision(store, "r1", False, approver="first")
    assert await record_approval_decision(store, "r1", True, approver="second")
    decision = await _decision(store, "r1")
    assert decision is not None and decision["approver"] == "second"


async def test_no_pending_request_is_reported() -> None:
    store = InMemoryCheckpointStore()
    await store.save(Checkpoint(run_id="idle", tenant_id="acme", query="q"))
    reasons: list[str] = []
    assert not await record_approval_decision(
        store, "idle", True, approver="rev", reason_out=reasons
    )
    assert not await record_approval_decision(
        store, "missing", True, approver="rev", reason_out=reasons
    )
    assert reasons == [DECISION_NO_PENDING, DECISION_NO_PENDING]


class _InterleavingStore(InMemoryCheckpointStore):
    """Yields inside ``load`` so two decisions both read before either writes."""

    conflicts = 0

    async def save(self, checkpoint: Checkpoint) -> None:
        from baselith.core.orchestration.checkpoint_errors import (
            CheckpointConflictError,
        )

        try:
            await super().save(checkpoint)
        except CheckpointConflictError:
            self.conflicts += 1
            raise

    async def load(self, run_id: str) -> Checkpoint | None:
        loaded = await super().load(run_id)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return loaded


async def test_two_concurrent_decisions_exactly_one_wins() -> None:
    store = _InterleavingStore()
    await store.save(_paused("r1"))
    reasons: list[str] = []

    async def decide(approved: bool, who: str) -> bool:
        return await record_approval_decision(
            store,
            "r1",
            approved,
            approver=who,
            expected_tool="send",
            expected_digest=_DIGEST,
            allow_overwrite=False,
            reason_out=reasons,
        )

    results = await asyncio.gather(decide(True, "a"), decide(False, "b"))
    assert sorted(results) == [False, True]
    assert reasons == [DECISION_ALREADY_DECIDED]
    # Both read the undecided slot; the loser's write lost the version check.
    assert store.conflicts == 1
    decision = await _decision(store, "r1")
    winner = "a" if results[0] else "b"
    assert decision is not None and decision["approver"] == winner


async def test_two_concurrent_decisions_sqlite(tmp_path: Any) -> None:
    from baselith.core.orchestration.checkpoint_sqlite import SQLiteCheckpointStore

    path = tmp_path / "c.db"
    first, second = SQLiteCheckpointStore(path), SQLiteCheckpointStore(path)
    try:
        await first.save(_paused("r1"))

        async def decide(store: Any, who: str) -> bool:
            return await record_approval_decision(
                store, "r1", True, approver=who, allow_overwrite=False
            )

        results = await asyncio.gather(decide(first, "a"), decide(second, "b"))
        assert sorted(results) == [False, True]
    finally:
        first.close()
        second.close()
