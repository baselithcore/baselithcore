"""The liveness-probe shortcut trusts only a connection it verified moments ago."""

from __future__ import annotations

import pytest

from baselith.core.db._pool_check import RecentUseCheck

pytestmark = [pytest.mark.unit]


class _Conn:
    pass


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _check(skip: float = 2.0) -> tuple[RecentUseCheck, list[object], _Clock]:
    probed: list[object] = []
    clock = _Clock()
    return RecentUseCheck(probed.append, skip, clock=clock), probed, clock


def test_a_connection_never_probed_is_probed() -> None:
    check, probed, _ = _check()
    conn = _Conn()
    check.check(conn)
    assert probed == [conn]


def test_a_connection_probed_moments_ago_is_trusted() -> None:
    check, probed, clock = _check(skip=2.0)
    conn = _Conn()
    check.check(conn)
    clock.now += 1.9
    check.check(conn)
    assert probed == [conn] and check.skipped == 1


def test_a_busy_connection_is_still_probed_once_per_window() -> None:
    check, probed, clock = _check(skip=2.0)
    conn = _Conn()
    for _ in range(9):  # one checkout every half second, for four seconds
        check.check(conn)
        clock.now += 0.5
    # The window is exclusive: at exactly 2 s the connection is probed again.
    assert probed == [conn] * 3 and check.skipped == 6


def test_the_trust_is_per_connection() -> None:
    check, probed, _ = _check()
    fresh, other = _Conn(), _Conn()
    check.check(fresh)
    check.check(other)
    assert probed == [fresh, other]


def test_a_failing_probe_still_raises_so_the_pool_discards_the_connection() -> None:
    def _dead(_conn: object) -> None:
        raise ConnectionError("terminating connection due to administrator command")

    check = RecentUseCheck(_dead, 2.0)
    conn = _Conn()
    for _ in range(2):  # a failed probe earns no trust
        with pytest.raises(ConnectionError):
            check.check(conn)


def test_the_record_does_not_keep_a_connection_alive() -> None:
    import gc

    # A probe that records its argument would itself keep the connection.
    check = RecentUseCheck(lambda _conn: None, 2.0)
    conn = _Conn()
    check.check(conn)
    assert len(check._verified) == 1
    del conn
    gc.collect()
    assert len(check._verified) == 0


async def test_the_async_form_awaits_an_async_probe() -> None:
    calls: list[object] = []

    async def _probe(conn: object) -> None:
        calls.append(conn)

    check = RecentUseCheck(_probe, 2.0)
    conn = _Conn()
    await check.acheck(conn)
    await check.acheck(conn)
    assert calls == [conn]  # the second checkout was within the window
