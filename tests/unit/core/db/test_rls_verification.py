"""A posture check that could not run is a debt readiness must not forget.

``enforce_rls_posture`` used to log one warning and let a production pod serve
when the database was unreachable at boot, so RLS could be on in three places
and never once asked of the database. Pinned here: the debt is recorded (in
production, with RLS on, and nowhere else), the first live checkout re-probes,
only a sound posture clears it, and a request is never failed by it. Plus the
coverage advice for tenant tables the protected list does not name.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

import pytest

import baselith.core.db.connection as conn_mod
from baselith.core.db import rls_posture
from baselith.core.db.rls_posture import (
    ALLOW_BYPASS_ENV,
    RlsBypassError,
    RlsPosture,
    describe_rls_bypass,
    describe_rls_coverage_gaps,
    enforce_rls_posture,
    probe_rls_posture,
)
from baselith.core.db.rls_verification import (
    note_posture_check_skipped,
    reset_rls_verification,
    reverify_on_checkout,
    rls_unverified,
)

TABLES = ("interactions", "feedback")
SOUND = RlsPosture(role="baselith_runtime")


@pytest.fixture(autouse=True)
def _clean_state():
    reset_rls_verification()
    yield
    reset_rls_verification()


class _Storage:
    def __init__(self, *, postgres: bool = True, rls: bool = True) -> None:
        self.postgres_enabled = postgres
        self.db_rls_enabled = rls


def _environment(monkeypatch, *, production: bool, rls: bool = True) -> None:
    import baselith.core.config as config_module
    import baselith.core.utils.runtime_env as runtime_env

    monkeypatch.setattr(
        config_module, "get_storage_config", lambda: _Storage(rls=rls), raising=False
    )
    monkeypatch.setattr(runtime_env, "is_production_env", lambda: production)
    monkeypatch.delenv(ALLOW_BYPASS_ENV, raising=False)


def _probe_returns(monkeypatch, posture: RlsPosture | Exception) -> list[int]:
    calls: list[int] = []

    async def _probe(_conn: Any, tables: Any = ()) -> RlsPosture:
        calls.append(1)
        if isinstance(posture, Exception):
            raise posture
        return posture

    monkeypatch.setattr(rls_posture, "probe_rls_posture", _probe)
    return calls


# --------------------------------------------------------------------------
# Recording the debt
# --------------------------------------------------------------------------


def test_a_skipped_check_in_production_with_rls_is_recorded(monkeypatch) -> None:
    _environment(monkeypatch, production=True)
    note_posture_check_skipped("OperationalError")
    assert rls_unverified() is True


def test_outside_production_a_skipped_check_stays_a_warning(monkeypatch) -> None:
    _environment(monkeypatch, production=False)
    note_posture_check_skipped("OperationalError")
    assert rls_unverified() is False


def test_with_rls_off_nothing_is_ever_owed(monkeypatch) -> None:
    _environment(monkeypatch, production=True, rls=False)
    note_posture_check_skipped("OperationalError")
    assert rls_unverified() is False


async def test_an_unreachable_database_at_boot_leaves_production_unverified(
    monkeypatch,
) -> None:
    _environment(monkeypatch, production=True)

    @asynccontextmanager
    async def _down():
        raise ConnectionError("refused")
        yield  # pragma: no cover

    monkeypatch.setattr(conn_mod, "get_async_connection", _down)
    await enforce_rls_posture()  # never refuses an outage
    assert rls_unverified() is True


async def test_a_successful_boot_check_clears_an_earlier_debt(monkeypatch) -> None:
    _environment(monkeypatch, production=True)
    _probe_returns(monkeypatch, SOUND)
    note_posture_check_skipped("timeout")

    class _Conn:
        async def __aenter__(self) -> _Conn:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

    monkeypatch.setattr(conn_mod, "get_async_connection", lambda: _Conn())
    await enforce_rls_posture()
    assert rls_unverified() is False


async def test_the_startup_timeout_path_records_the_debt(monkeypatch) -> None:
    from baselith.core.api import startup_checks

    _environment(monkeypatch, production=True)
    monkeypatch.setattr(startup_checks, "STARTUP_DB_PROBE_TIMEOUT_S", 0.01)

    async def _hangs() -> None:
        await asyncio.sleep(5)

    monkeypatch.setattr(rls_posture, "enforce_rls_posture", _hangs)
    await startup_checks._enforce_rls_posture(False)
    assert rls_unverified() is True


# --------------------------------------------------------------------------
# Paying it on a live checkout
# --------------------------------------------------------------------------


async def test_a_sound_posture_on_the_first_checkout_clears_the_debt(
    monkeypatch,
) -> None:
    _environment(monkeypatch, production=True)
    calls = _probe_returns(monkeypatch, SOUND)
    note_posture_check_skipped("timeout")

    await reverify_on_checkout(object())  # type: ignore[arg-type]

    assert calls == [1]
    assert rls_unverified() is False


async def test_nothing_is_probed_when_nothing_is_owed(monkeypatch) -> None:
    _environment(monkeypatch, production=True)
    calls = _probe_returns(monkeypatch, SOUND)
    await reverify_on_checkout(object())  # type: ignore[arg-type]
    assert calls == []


async def test_a_bypassing_role_keeps_the_pod_unverified(monkeypatch) -> None:
    _environment(monkeypatch, production=True)
    _probe_returns(monkeypatch, RlsPosture(role="postgres", is_superuser=True))
    note_posture_check_skipped("timeout")

    await reverify_on_checkout(object())  # type: ignore[arg-type]

    assert rls_unverified() is True  # and no exception escaped


async def test_an_accepted_bypass_is_not_a_debt(monkeypatch) -> None:
    _environment(monkeypatch, production=True)
    monkeypatch.setenv(ALLOW_BYPASS_ENV, "true")
    _probe_returns(monkeypatch, RlsPosture(role="postgres", is_superuser=True))
    note_posture_check_skipped("timeout")

    await reverify_on_checkout(object())  # type: ignore[arg-type]

    assert rls_unverified() is False


async def test_a_failing_probe_backs_off_instead_of_hammering(monkeypatch) -> None:
    _environment(monkeypatch, production=True)
    calls = _probe_returns(monkeypatch, RuntimeError("catalog read refused"))
    note_posture_check_skipped("timeout")

    await reverify_on_checkout(object())  # type: ignore[arg-type]
    await reverify_on_checkout(object())  # type: ignore[arg-type]

    assert calls == [1]  # the second checkout is inside the back-off window
    assert rls_unverified() is True


async def test_concurrent_checkouts_share_one_probe(monkeypatch) -> None:
    _environment(monkeypatch, production=True)
    started: list[int] = []
    release = asyncio.Event()

    async def _slow(_conn: Any, tables: Any = ()) -> RlsPosture:
        started.append(1)
        await release.wait()
        return SOUND

    monkeypatch.setattr(rls_posture, "probe_rls_posture", _slow)
    note_posture_check_skipped("timeout")

    first = asyncio.create_task(reverify_on_checkout(object()))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    await reverify_on_checkout(object())  # type: ignore[arg-type]  # skipped
    release.set()
    await first

    assert started == [1]
    assert rls_unverified() is False


class _PoolConn:
    def __init__(self) -> None:
        self.executed: list[Any] = []

    @asynccontextmanager
    async def cursor(self, **_kw: Any):
        outer = self

        class _Cur:
            async def execute(self, query: Any, params: Any = None) -> None:
                outer.executed.append(query)

        yield _Cur()


class _Pool:
    def __init__(self) -> None:
        self.conn = _PoolConn()
        self.closed = False

    async def open(self) -> None:
        return None

    @asynccontextmanager
    async def connection(self, timeout: Any = None):
        yield self.conn


async def test_the_pool_checkout_pays_the_debt_and_still_yields(monkeypatch) -> None:
    _environment(monkeypatch, production=True)
    calls = _probe_returns(monkeypatch, SOUND)
    pool = _Pool()
    monkeypatch.setattr(conn_mod, "_ASYNC_POOL", pool)
    note_posture_check_skipped("timeout")

    async with conn_mod.get_async_connection() as conn:
        assert conn is pool.conn
        assert rls_unverified() is False  # cleared before the caller's work
    assert calls == [1]


async def test_a_failing_reprobe_never_fails_the_request(monkeypatch) -> None:
    _environment(monkeypatch, production=True)
    _probe_returns(monkeypatch, RuntimeError("boom"))
    pool = _Pool()
    monkeypatch.setattr(conn_mod, "_ASYNC_POOL", pool)
    note_posture_check_skipped("timeout")

    async with conn_mod.get_async_connection() as conn:
        assert conn is pool.conn
    assert rls_unverified() is True


async def test_checkout_without_a_debt_issues_no_probe(monkeypatch) -> None:
    _environment(monkeypatch, production=True)
    calls = _probe_returns(monkeypatch, SOUND)
    pool = _Pool()
    monkeypatch.setattr(conn_mod, "_ASYNC_POOL", pool)

    async with conn_mod.get_async_connection():
        pass
    assert calls == []


# --------------------------------------------------------------------------
# Coverage advice
# --------------------------------------------------------------------------


def test_a_covered_deployment_has_no_gaps_to_report() -> None:
    assert describe_rls_coverage_gaps(SOUND) is None


def test_each_kind_of_gap_is_named() -> None:
    verdict = describe_rls_coverage_gaps(
        RlsPosture(
            role="app",
            uncovered_tables=("plug_notes",),
            owned_extra_tables=("plug_log",),
            payload_tenant_tables=("vs_docs",),
        )
    )
    assert verdict is not None
    for fragment in ("plug_notes", "plug_log", "vs_docs", "FORCE ROW LEVEL SECURITY"):
        assert fragment in verdict
    assert "JSONB" in verdict


def test_gaps_never_become_a_bypass_verdict() -> None:
    """Advice about tables this repository did not create must not refuse a boot."""
    posture = RlsPosture(
        role="app",
        uncovered_tables=("plug_notes",),
        owned_extra_tables=("plug_log",),
        payload_tenant_tables=("vs_docs",),
    )
    assert describe_rls_bypass(posture) is None


class _Cursor:
    def __init__(self, other: list[Any], vectors: list[Any]) -> None:
        self._other = other
        self._vectors = vectors
        self._last = ""
        self.statements: list[tuple[str, object]] = []

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, sql: str, params: object = None) -> None:
        self._last = sql
        self.statements.append((sql, params))

    async def fetchone(self) -> Any:
        return ("app", False, False)

    async def fetchall(self) -> Any:
        if "NOT (c.relname = ANY" in self._last:
            return self._other
        if "left(c.relname, 3)" in self._last:
            return self._vectors
        return [("interactions", True, False, False)]


class _Conn:
    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    def cursor(self) -> _Cursor:
        return self._cursor


async def test_the_probe_classifies_tenant_tables_outside_the_protected_list() -> None:
    cursor = _Cursor(
        other=[
            # (relname, rls_on, forced, is_owner, has_policy)
            ("plug_open", False, False, True, False),
            ("plug_nopolicy", True, False, False, False),
            ("plug_owned", True, False, True, True),
            ("plug_forced", True, True, True, True),
            ("plug_sound", True, False, False, True),
        ],
        vectors=[("vs_docs",), ("vs_notes",)],
    )
    posture = await probe_rls_posture(_Conn(cursor), ("interactions",))  # type: ignore[arg-type]

    assert posture.uncovered_tables == ("plug_nopolicy", "plug_open")
    assert posture.owned_extra_tables == ("plug_owned",)
    assert posture.payload_tenant_tables == ("vs_docs", "vs_notes")


async def test_the_other_tables_query_excludes_the_protected_set() -> None:
    cursor = _Cursor(other=[], vectors=[])
    await probe_rls_posture(_Conn(cursor), ("interactions", "feedback"))  # type: ignore[arg-type]
    (scan,) = [
        params for sql, params in cursor.statements if "NOT (c.relname = ANY" in sql
    ]
    assert scan == (["interactions", "feedback"],)


async def test_gaps_are_logged_but_a_sound_role_still_boots_in_production(
    monkeypatch,
) -> None:
    _environment(monkeypatch, production=True)
    _probe_returns(
        monkeypatch,
        RlsPosture(role="app", uncovered_tables=("plug_notes",)),
    )

    class _Scope:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *exc: object) -> bool:
            return False

    class _C:
        async def __aenter__(self) -> _C:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

    monkeypatch.setattr(conn_mod, "system_tenant_scope", lambda: _Scope())
    monkeypatch.setattr(conn_mod, "get_async_connection", lambda: _C())
    errors: list[str] = []
    monkeypatch.setattr(
        rls_posture.logger,
        "error",
        lambda template, *a: errors.append(template % a if a else template),
    )

    await enforce_rls_posture()  # no RlsBypassError

    assert any("plug_notes" in message for message in errors)


async def test_a_bypassing_role_still_refuses_production_boot(monkeypatch) -> None:
    """The existing refusal is untouched by the coverage advice."""
    _environment(monkeypatch, production=True)
    _probe_returns(
        monkeypatch,
        RlsPosture(role="postgres", is_superuser=True, uncovered_tables=("t",)),
    )

    class _C:
        async def __aenter__(self) -> _C:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

    monkeypatch.setattr(conn_mod, "get_async_connection", lambda: _C())
    with pytest.raises(RlsBypassError):
        await enforce_rls_posture()
