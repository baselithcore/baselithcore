"""``list_pending_approvals``: the runs a reviewer still has to decide.

The operator surface that lists them used to inline the store reads and the
shaping; this is the core API anyone can call. It never carries the person's
prompt, skips a slot already decided, survives a corrupt row, and reads across
tenants as the system tenant only when no tenant was asked for.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

import pytest

from baselith.core import context as core_context
from baselith.core.context import TenantContextError, get_current_tenant_id
from baselith.core.db.session_setup import SYSTEM_TENANT_ID
from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    STATUS_RUNNING,
    Checkpoint,
    InMemoryCheckpointStore,
    record_approval_decision,
)
from baselith.core.orchestration.checkpoint_approval_match import new_pending_request
from baselith.core.orchestration.checkpoint_approvals import (
    MAX_PENDING_APPROVALS,
    PendingApproval,
    list_pending_approvals,
)
from tests.unit.core.orchestration import test_checkpoint_store_contract as _contract

pytestmark = [pytest.mark.unit]

#: The store-contract suite's backend fixture (memory, SQLite, and Postgres
#: when ``BASELITH_TEST_REAL_DB=1`` points at a server; skipped otherwise).
open_store = _contract.open_store

_PROMPT = "please wire 5000 EUR to my landlord, IBAN in the attachment"


def _paused(
    run_id: str,
    *,
    tenant_id: str | None = "acme",
    tool: str = "send_payment",
    digest: str | None = "d" * 64,
    preview: str | None = '{"amount": 5000}',
) -> Checkpoint:
    checkpoint = Checkpoint(
        run_id=run_id,
        tenant_id=tenant_id,
        query=_PROMPT,
        intent="payments",
        status=STATUS_AWAITING_APPROVAL,
        pending_approval=new_pending_request(
            tool,
            "external_side_effect",
            digest,
            None,
            scope="node-1",
            occurrence=0,
            preview=preview,
        ),
    )
    return checkpoint


async def _seed(store: Any, *checkpoints: Checkpoint) -> None:
    for checkpoint in checkpoints:
        await store.save(checkpoint)


def _age(store: InMemoryCheckpointStore, **updated_at: float) -> None:
    """Set stored ``updated_at`` values (``save`` stamps the current time)."""
    for run_id, value in updated_at.items():
        store._store[run_id]["updated_at"] = value


async def test_a_pending_run_is_listed_with_its_request() -> None:
    store = InMemoryCheckpointStore()
    paused = _paused("r1")
    await _seed(store, paused)
    [entry] = await list_pending_approvals(store)
    assert entry == PendingApproval(
        run_id="r1",
        tenant_id="acme",
        tool_name="send_payment",
        category="external_side_effect",
        scope="node-1",
        requested_at=paused.pending_approval["requested_at"],  # type: ignore[index]
        args_digest="d" * 64,
        args_preview='{"amount": 5000}',
        intent="payments",
    )


async def test_the_persons_prompt_is_never_carried() -> None:
    store = InMemoryCheckpointStore()
    await _seed(store, _paused("r1"))
    entries = await list_pending_approvals(store)
    assert not hasattr(entries[0], "query")
    assert "landlord" not in repr(entries)


async def test_optional_fields_are_none_when_the_request_lacks_them() -> None:
    store = InMemoryCheckpointStore()
    await _seed(store, _paused("r1", digest=None, preview=None))
    [entry] = await list_pending_approvals(store)
    assert (entry.args_digest, entry.args_preview) == (None, None)


async def test_runs_not_awaiting_approval_are_not_listed() -> None:
    store = InMemoryCheckpointStore()
    await _seed(
        store,
        _paused("r1"),
        Checkpoint(run_id="r2", tenant_id="acme", query="q", status=STATUS_RUNNING),
    )
    assert [e.run_id for e in await list_pending_approvals(store)] == ["r1"]


async def test_a_slot_already_decided_is_skipped() -> None:
    store = InMemoryCheckpointStore()
    await _seed(store, _paused("r1"), _paused("r2"))
    assert await record_approval_decision(store, "r1", True, approver="gio")
    assert [e.run_id for e in await list_pending_approvals(store)] == ["r2"]


async def test_tenant_filter() -> None:
    store = InMemoryCheckpointStore()
    await _seed(store, _paused("r1", tenant_id="acme"), _paused("r2", tenant_id="x"))
    assert [e.run_id for e in await list_pending_approvals(store, tenant_id="x")] == [
        "r2"
    ]
    assert {e.run_id for e in await list_pending_approvals(store)} == {"r1", "r2"}


async def test_newest_first_and_limited() -> None:
    store = InMemoryCheckpointStore()
    await _seed(store, _paused("old"), _paused("new"), _paused("mid"))
    _age(store, old=100.0, new=300.0, mid=200.0)
    assert [e.run_id for e in await list_pending_approvals(store, limit=2)] == [
        "new",
        "mid",
    ]
    assert await list_pending_approvals(store, limit=0) == []


async def test_decided_slots_do_not_eat_into_the_limit() -> None:
    store = InMemoryCheckpointStore()
    await _seed(store, _paused("decided"), _paused("a"), _paused("b"))
    await record_approval_decision(store, "decided", False, approver="gio")
    _age(store, decided=900.0, a=200.0, b=100.0)
    assert [e.run_id for e in await list_pending_approvals(store, limit=2)] == [
        "a",
        "b",
    ]


class _SpyStore(InMemoryCheckpointStore):
    def __init__(self) -> None:
        super().__init__()
        self.limits: list[int] = []
        self.broken: set[str] = set()

    async def list_runs(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.limits.append(kwargs["limit"])
        return await super().list_runs(**kwargs)

    async def load(self, run_id: str) -> Checkpoint | None:
        if run_id in self.broken:
            raise ValueError("corrupt row")
        return await super().load(run_id)


async def test_limit_is_capped() -> None:
    store = _SpyStore()
    await _seed(store, _paused("r1"))
    await list_pending_approvals(store, limit=10_000)
    assert store.limits and max(store.limits) <= MAX_PENDING_APPROVALS == 500


async def test_one_corrupt_row_never_fails_the_listing() -> None:
    store = _SpyStore()
    await _seed(store, _paused("bad"), _paused("ok"))
    _age(store, bad=200.0, ok=1.0)
    store.broken.add("bad")
    assert [e.run_id for e in await list_pending_approvals(store)] == ["ok"]


@pytest.mark.parametrize(
    "pending",
    [
        None,
        "not a mapping",
        {"category": "external_side_effect"},
        {"tool_name": 7, "category": "external_side_effect"},
        {"tool_name": "t", "category": None},
    ],
)
async def test_a_malformed_slot_is_skipped(pending: Any) -> None:
    store = InMemoryCheckpointStore()
    malformed = _paused("bad")
    malformed.pending_approval = pending
    await _seed(store, malformed, _paused("ok"))
    assert [e.run_id for e in await list_pending_approvals(store)] == ["ok"]


async def test_a_store_without_list_runs_still_answers() -> None:
    class _Protocol:
        def __init__(self) -> None:
            self.inner = InMemoryCheckpointStore()

        async def load(self, run_id: str) -> Checkpoint | None:
            return await self.inner.load(run_id)

        async def list_resumable(
            self, tenant_id: str | None = None, *, limit: int | None = None
        ) -> list[str]:
            return await self.inner.list_resumable(tenant_id, limit=limit)

    store = _Protocol()
    await _seed(store.inner, _paused("r1"))
    assert [e.run_id for e in await list_pending_approvals(store)] == ["r1"]


# --- tenancy under row-level security -----------------------------------------


@contextmanager
def _no_tenant() -> Any:
    token = core_context._tenant_context.set(None)
    try:
        yield
    finally:
        core_context._tenant_context.reset(token)


class _RlsStore(InMemoryCheckpointStore):
    """Refuses to answer without a bound tenant, like the pool under RLS."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[str] = []

    def _require_tenant(self) -> None:
        if core_context._tenant_context.get() is None:
            raise TenantContextError("no tenant bound")
        self.seen.append(get_current_tenant_id())

    async def list_runs(self, **kwargs: Any) -> list[dict[str, Any]]:
        self._require_tenant()
        return await super().list_runs(**kwargs)

    async def load(self, run_id: str) -> Checkpoint | None:
        self._require_tenant()
        return await super().load(run_id)


async def test_a_cross_tenant_listing_reads_as_the_system_tenant() -> None:
    store = _RlsStore()
    await _seed(store, _paused("r1", tenant_id="acme"), _paused("r2", tenant_id="x"))
    store.seen.clear()
    with _no_tenant():
        entries = await list_pending_approvals(store)
    assert {e.run_id for e in entries} == {"r1", "r2"}
    assert store.seen and set(store.seen) == {SYSTEM_TENANT_ID}


async def test_a_tenant_listing_keeps_the_callers_binding() -> None:
    store = _RlsStore()
    await _seed(store, _paused("r1", tenant_id="acme"))
    store.seen.clear()
    token = core_context.set_tenant_context("acme")
    try:
        entries = await list_pending_approvals(store, tenant_id="acme")
    finally:
        core_context.reset_tenant_context(token)
    assert [e.run_id for e in entries] == ["r1"]
    assert set(store.seen) == {"acme"}


# --- every backend ------------------------------------------------------------


async def test_every_store_backend_lists_and_skips_decided(
    open_store: Callable[[], Any],
) -> None:
    store = open_store()
    await _seed(
        store,
        _paused("r1", tenant_id="acme"),
        _paused("r2", tenant_id="acme"),
        Checkpoint(run_id="r3", tenant_id="acme", query="q", status=STATUS_RUNNING),
    )
    await record_approval_decision(store, "r2", True, approver="gio")
    entries = await list_pending_approvals(open_store(), tenant_id="acme")
    assert [e.run_id for e in entries] == ["r1"]
    assert entries[0].tool_name == "send_payment"
    assert "landlord" not in repr(entries)
