"""The startup probes run concurrently and fail in a fixed order.

The health checks used to await PostgreSQL, Redis and the LLM preflight one
after another, so a degraded infrastructure paid every timeout in series. They
now run as independent chains. What must not change is which error a failed
boot reports: the checks that refuse to start the process are ranked, and the
earliest-ranked failure is raised whatever the timing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from baselith.core.api import startup_checks
from baselith.core.api._probe_group import run_in_precedence
from baselith.core.api._schema_check import SchemaRevisionMismatchError
from baselith.core.services.llm.preflight import LLMPreflightError

# --------------------------------------------------------------------------
# run_in_precedence
# --------------------------------------------------------------------------


async def _after(delay: float, outcome: BaseException | None = None) -> None:
    await asyncio.sleep(delay)
    if outcome is not None:
        raise outcome


async def test_independent_awaitables_overlap() -> None:
    loop = asyncio.get_running_loop()
    started = loop.time()

    await run_in_precedence(_after(0.15), _after(0.15), _after(0.15))

    assert loop.time() - started < 0.36  # three in series would be 0.45 s


async def test_the_first_listed_failure_wins_even_when_a_later_one_fails_first() -> (
    None
):
    with pytest.raises(RuntimeError, match="high"):
        await run_in_precedence(
            _after(0.08, RuntimeError("high")),
            _after(0.0, ValueError("low")),
        )


async def test_a_failure_cancels_lower_precedence_work() -> None:
    finished: list[str] = []

    async def slow_low() -> None:
        try:
            await asyncio.sleep(5)
            finished.append("low")
        except asyncio.CancelledError:
            finished.append("cancelled")
            raise

    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(RuntimeError, match="high"):
        await run_in_precedence(_after(0.0, RuntimeError("high")), slow_low())

    assert finished == ["cancelled"]
    assert loop.time() - started < 1


async def test_a_lower_precedence_failure_waits_for_the_higher_ones() -> None:
    """A fast low-priority failure must not pre-empt a slow high-priority one."""
    with pytest.raises(KeyError):
        await run_in_precedence(_after(0.05), _after(0.0, KeyError("low")))


async def test_cancelling_the_caller_cancels_every_child() -> None:
    seen: list[str] = []

    async def child(name: str) -> None:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            seen.append(name)
            raise

    runner = asyncio.create_task(run_in_precedence(child("a"), child("b")))
    await asyncio.sleep(0.02)
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await runner

    assert sorted(seen) == ["a", "b"]


async def test_no_awaitables_is_a_no_op() -> None:
    await run_in_precedence()


# --------------------------------------------------------------------------
# run_startup_health_checks
# --------------------------------------------------------------------------


Plan = dict[str, tuple[float, BaseException | None]]


@pytest.fixture
def chains(monkeypatch: pytest.MonkeyPatch) -> Plan:
    """Replace every probe with a fake whose delay and outcome a test sets.

    The returned plan is read at call time: ``chains["rls"] = (0.1, exc)``.
    """
    plan: Plan = {
        name: (0.0, None) for name in ("probe", "rls", "redis", "schema", "llm")
    }

    def fake(name: str) -> Callable[..., Awaitable[bool | None]]:
        async def _run(*_a: object, **_k: object) -> bool | None:
            delay, outcome = plan[name]
            await _after(delay, outcome)
            return True if name == "probe" else None

        return _run

    monkeypatch.setattr(startup_checks, "POSTGRES_ENABLED", True)
    monkeypatch.setattr(startup_checks, "CACHE_REDIS_URL", "redis://cache:6379/0")
    monkeypatch.setattr(startup_checks, "is_production_env", lambda: True)
    monkeypatch.setattr(startup_checks, "_probe_postgres", fake("probe"))
    monkeypatch.setattr(startup_checks, "_enforce_rls_posture", fake("rls"))
    monkeypatch.setattr(startup_checks, "_ping_redis", fake("redis"))
    monkeypatch.setattr(startup_checks, "check_schema_revision", fake("schema"))

    async def _policy(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(startup_checks, "evicting_policy", _policy)
    monkeypatch.setattr(
        "baselith.core.services.llm.preflight.run_llm_preflight", fake("llm")
    )
    return plan


async def test_the_chains_overlap_instead_of_adding_up(chains: Plan) -> None:
    for name in ("probe", "redis", "llm"):
        chains[name] = (0.15, None)
    loop = asyncio.get_running_loop()
    started = loop.time()

    await startup_checks.run_startup_health_checks()

    assert loop.time() - started < 0.36  # in series: 0.45 s


async def test_a_chain_keeps_its_internal_order(
    chains: Plan, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RLS posture needs the probe's pool; the eviction read needs the ping."""
    order: list[str] = []

    def stamp(
        name: str, real: Callable[..., Awaitable[object]]
    ) -> Callable[..., Awaitable[object]]:
        async def _run(*a: object, **k: object) -> object:
            order.append(f"{name}:start")
            out = await real(*a, **k)
            order.append(f"{name}:end")
            return out

        return _run

    for attr in ("_probe_postgres", "_enforce_rls_posture", "_ping_redis"):
        monkeypatch.setattr(
            startup_checks, attr, stamp(attr, getattr(startup_checks, attr))
        )
    chains["probe"] = (0.03, None)
    chains["redis"] = (0.03, None)

    await startup_checks.run_startup_health_checks()

    assert order.index("_probe_postgres:end") < order.index(
        "_enforce_rls_posture:start"
    )


@pytest.mark.parametrize(
    ("failing", "expected"),
    [
        (("rls", "schema", "llm"), "rls"),
        (("schema", "llm"), "schema"),
        (("llm",), "llm"),
        (("rls", "llm"), "rls"),
    ],
)
async def test_the_reported_failure_is_the_one_the_serial_order_reported(
    chains: Plan, failing: tuple[str, ...], expected: str
) -> None:
    errors: dict[str, BaseException] = {
        "rls": RuntimeError("rls posture"),
        "schema": SchemaRevisionMismatchError("schema behind head"),
        "llm": LLMPreflightError("strict preflight"),
    }
    # Make the highest-ranked failure the *slowest*, so the order it is
    # reported in cannot be an accident of who answered first.
    for rank, name in enumerate(failing):
        chains[name] = (0.04 * (len(failing) - rank), errors[name])

    with pytest.raises(type(errors[expected])) as caught:
        await startup_checks.run_startup_health_checks()

    assert caught.value is errors[expected]


async def test_a_refused_boot_does_not_wait_for_the_slow_lower_ranked_probe(
    chains: Plan,
) -> None:
    chains["rls"] = (0.0, RuntimeError("rls posture"))
    chains["llm"] = (5.0, None)  # a hung local endpoint
    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(RuntimeError, match="rls posture"):
        await startup_checks.run_startup_health_checks()

    assert loop.time() - started < 1


async def test_an_unreachable_redis_still_does_not_stop_the_boot(
    chains: Plan,
) -> None:
    chains["redis"] = (0.0, ConnectionError("down"))

    await startup_checks.run_startup_health_checks()
