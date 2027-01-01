"""An interrupted tenant binding leaves no memo behind (RLS session scope).

``set_config`` may have reached the server although the caller never saw it
return: a cancelled task, a timeout, a dropped reply. The session is then bound
to a tenant the memo does not name, and the connection goes back to the pool.
Trusting the old memo would serve its tenant with the other one's rows.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.db import connection as conn_mod


class _Session:
    """A pooled connection whose server keeps what it was last told."""

    def __init__(self) -> None:
        self.bound: str | None = None
        self.round_trips = 0
        self.interrupt: BaseException | None = None

    def _run(self, _sql: str, params: tuple[Any, ...]) -> None:
        self.round_trips += 1
        self.bound = params[0]
        if self.interrupt is not None:
            error, self.interrupt = self.interrupt, None
            raise error


class _SyncSession(_Session):
    @contextmanager
    def cursor(self):
        yield SimpleNamespace(execute=self._run)


class _AsyncSession(_Session):
    @asynccontextmanager
    async def cursor(self):
        async def execute(sql: str, params: tuple[Any, ...]) -> None:
            self._run(sql, params)

        yield SimpleNamespace(execute=execute)


@pytest.fixture
def as_tenant(monkeypatch):
    def _switch(tenant: str) -> None:
        monkeypatch.setattr(conn_mod, "_current_tenant_for_session", lambda: tenant)

    return _switch


async def test_a_cancelled_async_binding_is_applied_again(as_tenant) -> None:
    session: Any = _AsyncSession()
    as_tenant("t1")
    await conn_mod._async_apply_tenant(session)

    as_tenant("t2")
    session.interrupt = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await conn_mod._async_apply_tenant(session)
    assert session.bound == "t2"

    as_tenant("t1")
    await conn_mod._async_apply_tenant(session)
    assert session.bound == "t1"


def test_an_interrupted_sync_binding_is_applied_again(as_tenant) -> None:
    session: Any = _SyncSession()
    as_tenant("t1")
    conn_mod._sync_apply_tenant(session)

    as_tenant("t2")
    session.interrupt = TimeoutError("the reply never came")
    with pytest.raises(TimeoutError):
        conn_mod._sync_apply_tenant(session)

    as_tenant("t1")
    conn_mod._sync_apply_tenant(session)
    assert session.bound == "t1"


async def test_the_memo_still_saves_the_round_trip_afterwards(as_tenant) -> None:
    session: Any = _AsyncSession()
    as_tenant("t1")
    session.interrupt = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await conn_mod._async_apply_tenant(session)

    await conn_mod._async_apply_tenant(session)
    await conn_mod._async_apply_tenant(session)
    assert session.round_trips == 2
