"""What is known about a call's effect, and what the ledger does with it."""

from __future__ import annotations

import smtplib
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from baselith.core.orchestration.idempotency import (
    InMemoryToolLedger,
    ToolCallInFlight,
    ToolOutcome,
    ToolOutcomeUnknown,
    derive_call_key,
)
from baselith.core.orchestration.tool_effects import (
    EffectUnknownError,
    claim_effect,
    effect_of_failure,
    effect_of_result,
    refusal_for,
    settle_effect,
)
from baselith.core.plugins.result import fail, ok, partial

RUN = {"run_id": "r1", "tool": "charge", "args": {"amount": 100}}


def _caused(outer: BaseException, inner: BaseException) -> BaseException:
    outer.__cause__ = inner
    return outer


def _requests(name: str) -> BaseException:
    requests = pytest.importorskip("requests")
    return getattr(requests.exceptions, name)("x")


class TestEffectOfFailure:
    @pytest.mark.parametrize(
        "make",
        [
            TimeoutError,
            ConnectionResetError,
            BrokenPipeError,
            lambda: ConnectionError("connection dropped"),
            lambda: httpx.ReadTimeout("x"),
            lambda: httpx.RemoteProtocolError("x"),
            lambda: httpx.WriteError("x"),
            lambda: _requests("ReadTimeout"),
            lambda: _requests("ChunkedEncodingError"),
            lambda: smtplib.SMTPServerDisconnected("x"),
            lambda: EffectUnknownError("reply too large"),
            lambda: _caused(RuntimeError("mail failed"), httpx.ReadTimeout("x")),
            # A retry that could not connect, after a send that was not answered.
            lambda: _caused(httpx.ConnectError("x"), httpx.ReadTimeout("x")),
        ],
    )
    def test_a_lost_answer_is_unknown(self, make: Callable[[], BaseException]) -> None:
        assert effect_of_failure(make()) == "unknown"

    @pytest.mark.parametrize(
        "make",
        [
            lambda: ValueError("no such account"),
            lambda: PermissionError("denied"),
            lambda: FileNotFoundError("x"),
            ConnectionRefusedError,
            lambda: httpx.ConnectError("x"),
            lambda: httpx.PoolTimeout("x"),
            lambda: _caused(httpx.ConnectTimeout("x"), TimeoutError()),
            lambda: _requests("ConnectTimeout"),
            lambda: _requests("HTTPError"),
            lambda: _caused(_requests("ConnectionError"), ConnectionRefusedError()),
        ],
    )
    def test_a_call_that_was_answered_or_never_sent_failed(
        self, make: Callable[[], BaseException]
    ) -> None:
        assert effect_of_failure(make()) == "failed"

    def test_a_chain_that_loops_ends(self) -> None:
        first, second = ValueError("a"), ValueError("b")
        first.__context__, second.__context__ = second, first
        assert effect_of_failure(first) == "failed"


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (ok("sent"), "landed"),
        (fail("declined"), "failed"),
        (partial(["one"], "half of it"), "landed"),
    ],
)
def test_a_failed_skill_failed_and_a_partial_one_stands(
    result: Any, expected: str
) -> None:
    assert effect_of_result(result, result.success) == expected


class TestClaim:
    async def test_an_unknown_call_is_held_until_somebody_resolves_it(self) -> None:
        ledger = InMemoryToolLedger()
        claim = await claim_effect(ledger, **RUN, occurrence=0)
        assert claim.held is None and claim.key
        await settle_effect(ledger, claim.key, "unknown", "timed out")

        again = await claim_effect(ledger, **RUN, occurrence=0)
        assert again.held is not None and again.held.status == "unknown"
        assert not again.held.is_replayable

        await ledger.fail(claim.key, "checked: it was not charged")
        assert (await claim_effect(ledger, **RUN, occurrence=0)).held is None

    async def test_a_call_left_in_flight_becomes_unknown_when_met_again(self) -> None:
        ledger = InMemoryToolLedger()
        first = await claim_effect(ledger, **RUN, occurrence=0)
        again = await claim_effect(ledger, **RUN, occurrence=0)
        assert again.held is not None
        recorded = await ledger.lookup(str(first.key))
        assert recorded is not None and recorded.status == "unknown"

    async def test_a_slow_holder_still_records_its_own_outcome(self) -> None:
        ledger = InMemoryToolLedger()
        first = await claim_effect(ledger, **RUN, occurrence=0)
        await claim_effect(ledger, **RUN, occurrence=0)
        await settle_effect(ledger, first.key, "landed", "receipt 7")
        again = await claim_effect(ledger, **RUN, occurrence=0)
        assert again.held is not None and again.held.result == "receipt 7"

    async def test_an_identical_call_waits_for_the_unknown_one(self) -> None:
        ledger = InMemoryToolLedger()
        first = await claim_effect(ledger, **RUN, occurrence=0)
        await settle_effect(ledger, first.key, "unknown", "timed out")
        for occurrence in (1, 2):
            claim = await claim_effect(ledger, **RUN, occurrence=occurrence)
            assert claim.held is not None, "the model asked again and it ran"
        other = await claim_effect(
            ledger, run_id="r1", tool="charge", args={"amount": 5}, occurrence=0
        )
        assert other.held is None
        await ledger.fail(str(first.key), "checked")
        assert (await claim_effect(ledger, **RUN, occurrence=1)).held is None

    async def test_an_identical_call_may_overlap_one_still_running(self) -> None:
        ledger = InMemoryToolLedger()
        await claim_effect(ledger, **RUN, occurrence=0)
        assert (await claim_effect(ledger, **RUN, occurrence=1)).held is None

    async def test_an_idempotent_tool_is_never_stuck(self) -> None:
        ledger = InMemoryToolLedger()
        first = await claim_effect(ledger, **RUN, occurrence=0, idempotent=True)
        again = await claim_effect(ledger, **RUN, occurrence=0, idempotent=True)
        assert again.held is None and again.key == first.key
        await settle_effect(ledger, again.key, "unknown", "x", idempotent=True)
        recorded = await ledger.lookup(str(first.key))
        assert recorded is not None and recorded.status == "failed"


class _Unreachable:
    async def _down(self, *args: Any, **kwargs: Any) -> Any:
        raise TimeoutError

    lookup = begin = complete = fail = mark_unknown = _down


class TestFailOpen:
    async def test_an_unreachable_ledger_lets_the_call_run(self) -> None:
        claim = await claim_effect(_Unreachable(), **RUN, occurrence=0)
        assert claim.held is None and claim.key is None

    @pytest.mark.parametrize("state", ["landed", "failed", "unknown"])
    async def test_and_never_takes_back_a_result(self, state: Any) -> None:
        await settle_effect(_Unreachable(), "key", state, "receipt")

    async def test_no_ledger_records_nothing(self) -> None:
        claim = await claim_effect(None, **RUN, occurrence=0)
        assert claim.key is None and claim.held is None
        await settle_effect(None, None, "landed", "x")


class _OlderLedger(InMemoryToolLedger):
    """A third-party ledger written before the state existed."""

    mark_unknown = None  # type: ignore[assignment]


async def test_a_ledger_without_the_state_still_holds_the_call() -> None:
    ledger = _OlderLedger()
    first = await claim_effect(ledger, **RUN, occurrence=0)
    await settle_effect(ledger, first.key, "unknown", "timed out")
    again = await claim_effect(ledger, **RUN, occurrence=0)
    assert again.held is not None and again.held.status == "in_flight"


async def test_marking_unknown_never_undoes_a_recorded_outcome() -> None:
    ledger = InMemoryToolLedger()
    key = derive_call_key("r1", "charge", {}, 0)
    await ledger.begin(key, run_id="r1", tool="charge")
    await ledger.complete(key, "receipt")
    await ledger.mark_unknown(key, "late")
    recorded = await ledger.lookup(key)
    assert recorded is not None and recorded.status == "completed"


def test_the_refusal_says_which_of_the_two_it_is() -> None:
    unknown = refusal_for("charge", ToolOutcome(status="unknown"))
    running = refusal_for("charge", ToolOutcome(status="in_flight"))
    assert isinstance(unknown, ToolOutcomeUnknown) and "unknown" in str(unknown)
    assert isinstance(running, ToolCallInFlight) and "in flight" in str(running)
    assert not isinstance(running, ToolOutcomeUnknown)
