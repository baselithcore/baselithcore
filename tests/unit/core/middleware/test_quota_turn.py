"""Quota units for work the HTTP middleware cannot see (a WebSocket turn).

``consume_quota_turn`` / ``refund_quota_turn`` are the middleware's own store
calls, taken once per turn: the same identity-and-tenant pair, the same
timestamp for the refund, the same "a store that cannot answer refuses" rule.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import baselith.core.middleware.quota as qm
from baselith.core.auth import AuthRole, AuthUser
from baselith.core.quotas.manager import QuotaExceededError, QuotaWindow

USER = AuthUser(user_id="u1", roles={AuthRole.USER}, tenant_id="t1")
ANONYMOUS = AuthUser(user_id="anonymous", roles={AuthRole.ANONYMOUS})


class _Store:
    def __init__(self, *, exceeded=False, error: Exception | None = None) -> None:
        self.exceeded = exceeded
        self.error = error
        self.consumed: list[tuple[str, str, object]] = []
        self.refunded: list[tuple[str, str, object]] = []

    async def check_and_consume_pair(self, ident, tid, *, now=None, **_):
        if self.error is not None:
            raise self.error
        if self.exceeded:
            raise QuotaExceededError(ident, QuotaWindow.MONTHLY, 3, 3)
        self.consumed.append((ident, tid, now))

    async def refund_pair(self, ident, tid, *, now=None, **_):
        if self.error is not None:
            raise self.error
        self.refunded.append((ident, tid, now))


@pytest.fixture
def install(monkeypatch):
    def _install(store: _Store, *, enabled: bool = True) -> _Store:
        monkeypatch.setattr(
            qm, "get_quota_config", lambda: SimpleNamespace(enabled=enabled)
        )
        monkeypatch.setattr(qm, "get_quota_manager", lambda: store)
        return store

    return _install


@pytest.mark.asyncio
async def test_a_unit_is_taken_for_the_identity_and_tenant_pair(install):
    store = install(_Store())

    ticket = await qm.consume_quota_turn(USER)

    assert ticket is not None
    assert store.consumed == [("u1", "t1", ticket.when)]


@pytest.mark.asyncio
@pytest.mark.parametrize("user", [None, ANONYMOUS])
async def test_nobody_is_metered_who_is_not_authenticated(install, user):
    store = install(_Store())

    assert await qm.consume_quota_turn(user) is None
    assert store.consumed == []


@pytest.mark.asyncio
async def test_quotas_off_takes_nothing(install):
    store = install(_Store(), enabled=False)

    assert await qm.consume_quota_turn(USER) is None
    assert store.consumed == []


@pytest.mark.asyncio
async def test_an_exhausted_window_raises_and_consumes_nothing(install):
    store = install(_Store(exceeded=True))

    with pytest.raises(QuotaExceededError) as raised:
        await qm.consume_quota_turn(USER)

    assert store.consumed == []
    # The monthly window rolls over on the first of the next month.
    assert qm.quota_retry_after(raised.value) >= 1


@pytest.mark.asyncio
async def test_a_store_that_cannot_answer_is_a_refusal_not_a_pass(install):
    install(_Store(error=ConnectionError("redis down")))

    with pytest.raises(qm.QuotaUnavailableError):
        await qm.consume_quota_turn(USER)


@pytest.mark.asyncio
async def test_the_refund_reuses_the_consumption_timestamp(install):
    store = install(_Store())
    ticket = await qm.consume_quota_turn(USER)

    await qm.refund_quota_turn(ticket)

    assert store.refunded == [("u1", "t1", ticket.when)]


@pytest.mark.asyncio
async def test_refunding_nothing_is_a_no_op(install):
    store = install(_Store())

    await qm.refund_quota_turn(None)

    assert store.refunded == []


@pytest.mark.asyncio
async def test_a_failed_refund_never_raises(install):
    store = install(_Store())
    ticket = await qm.consume_quota_turn(USER)
    store.error = ConnectionError("redis down")

    await qm.refund_quota_turn(ticket)  # leaves the unit spent, silently
