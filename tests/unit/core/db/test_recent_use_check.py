"""The liveness-probe shortcut trusts only a connection handed back moments ago."""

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


def test_a_connection_never_stamped_is_always_probed() -> None:
    check, probed, _ = _check()
    conn = _Conn()
    check.check(conn)
    assert probed == [conn]


def test_a_connection_handed_back_moments_ago_is_trusted() -> None:
    check, probed, clock = _check(skip=2.0)
    conn = _Conn()
    check.stamp(conn)
    clock.now += 1.9
    check.check(conn)
    assert probed == [] and check.skipped == 1


def test_a_connection_idle_past_the_window_is_probed_again() -> None:
    check, probed, clock = _check(skip=2.0)
    conn = _Conn()
    check.stamp(conn)
    clock.now += 2.0  # the window is exclusive: exactly the limit is probed
    check.check(conn)
    assert probed == [conn] and check.probed == 1


def test_the_stamp_is_per_connection() -> None:
    check, probed, _ = _check()
    fresh, other = _Conn(), _Conn()
    check.stamp(fresh)
    check.check(other)
    assert probed == [other]


def test_a_failing_probe_still_raises_so_the_pool_discards_the_connection() -> None:
    def _dead(_conn: object) -> None:
        raise ConnectionError("terminating connection due to administrator command")

    check = RecentUseCheck(_dead, 2.0)
    with pytest.raises(ConnectionError):
        check.check(_Conn())


def test_the_stamp_does_not_keep_a_connection_alive() -> None:
    import gc

    check, _, _ = _check()
    conn = _Conn()
    check.stamp(conn)
    del conn
    gc.collect()
    assert len(check._returned) == 0


async def test_the_async_form_awaits_an_async_probe() -> None:
    calls: list[object] = []

    async def _probe(conn: object) -> None:
        calls.append(conn)

    check = RecentUseCheck(_probe, 2.0)
    conn = _Conn()
    await check.acheck(conn)
    await check.astamp(conn)
    await check.acheck(conn)
    assert calls == [conn]  # the second checkout was within the window
