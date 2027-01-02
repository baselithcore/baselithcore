"""The guarantees, each as a check that runs a loop and looks at what it did.

A check raises :class:`BrokenGuarantee` when the loop does not keep the
guarantee. Anything else a check raises means the suite itself is broken.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest

from baselith.core.config import orchestration
from baselith.core.orchestration import ledger_factory
from baselith.core.orchestration.autonomy import ApprovalPendingError
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.idempotency import InMemoryToolLedger
from baselith.core.orchestration.run_control import RunStoppedError, get_run_control
from baselith.core.orchestration.run_failure import is_budget_error

from .loop import Loop
from .script import CANARY, HOSTILE, Point, Script

#: How long a loop may take to stop once it is cancelled, or to finish at all.
PATIENCE_SECONDS = 10.0

#: Turns of the event loop that let calls started together all begin.
_SETTLE = 200

_ENVELOPE = re.compile(
    r"<untrusted_tool_output tool=[^>]*>.*?</untrusted_tool_output>", re.DOTALL
)


class BrokenGuarantee(AssertionError):
    """The loop did something the contract rules out."""


def _require(kept: bool, otherwise: str) -> None:
    if not kept:
        raise BrokenGuarantee(otherwise)


@dataclass
class Ended:
    """How a run ended: what it returned, or what it raised."""

    script: Script
    value: Any = None
    raised: BaseException | None = None

    def returned(self, says: Callable[[Any], bool]) -> bool:
        """The run returned, and its result says so."""
        return self.raised is None and says(self.value)

    def __str__(self) -> str:
        if self.raised is not None:
            return f"raised {type(self.raised).__name__}: {self.raised}"
        return f"returned {str(self.value)[:300]}"


async def _run(loop: Loop, script: Script, ledger: Any = None) -> Ended:
    """Run ``loop`` to its end, on a ledger of its own unless one is given."""
    with pytest.MonkeyPatch.context() as patch:
        chosen = InMemoryToolLedger() if ledger is None else ledger
        patch.setattr(ledger_factory, "_ledger", None if chosen is _UNBUILT else chosen)
        try:
            async with asyncio.timeout(PATIENCE_SECONDS) as patience:
                return Ended(script, value=await script.play(loop.run))
        except Exception as exc:
            assert not patience.expired(), f"{loop.name} did not end"
            return Ended(script, raised=exc)


async def _healthy(loop: Loop, **options: Any) -> Script:
    """The same run with nothing going wrong: how many calls there are to break."""
    ended = await _run(loop, Script(**options))
    assert ended.raised is None, f"{loop.name} fails without any fault: {ended}"
    script = ended.script
    assert script.model_calls or "model" not in loop.points, "no model call was made"
    assert script.effects or "tool" not in loop.points, "no tool call was made"
    return script


async def _each_position(loop: Loop, fault: Script) -> list[Ended]:
    """Break every model (or tool) call of the run in turn, one run each."""
    healthy = await _healthy(loop)
    calls = healthy.model_calls
    if fault.point == "tool":
        calls = healthy.effects or healthy.budget.tool_calls
    return [
        await _run(loop, replace_script(fault, position=position))
        for position in range(calls)
    ]


def replace_script(script: Script, **changes: Any) -> Script:
    """A fresh script with the same settings, and nothing recorded yet."""
    settings = {
        name: getattr(script, name)
        for name in ("fault", "point", "position", "output", "failure", "outside")
    }
    return Script(**{**settings, **changes})


def _stopped(ended: Ended) -> None:
    script = ended.script
    _require(
        script.started_after_fault == 0,
        f"{script.started_after_fault} more call(s) began after the stop at "
        f"{script.point} call {script.position}; the run {ended}",
    )


# -- the checks --------------------------------------------------------------


async def provider_failure(loop: Loop, _case: str) -> None:
    """A model that never answers ends in a stated failure, not in an answer."""
    ended = await _run(loop, Script(fault="provider", point="model"))
    _require(
        ended.raised is not None or ended.returned(loop.says_failed),
        f"no model call succeeded, yet the run {ended}",
    )


async def budget(loop: Loop, case: str) -> None:
    """A passed cap ends the run at once, and the ending says it was a cap.

    ``iterations``: the cap is on the steps of the loop, reached at its second.
    """
    if case == "iterations":
        endings = [await _run(loop, Script(fault="iterations"))]
    else:
        endings = await _each_position(loop, Script(fault="budget", point=_point(case)))
    for ended in endings:
        _require(
            (ended.raised is not None and is_budget_error(ended.raised))
            or ended.returned(loop.says_over_budget),
            f"a cap was passed at {case} call {ended.script.position}, and the run "
            f"{ended}",
        )
        _stopped(ended)


async def approval(loop: Loop, _case: str) -> None:
    """A call that needs a person suspends the run, which stays suspended."""
    ended = await _run(loop, Script(fault="approval", point="tool"))
    _require(ended.script.effects == 0, "the tool ran without the approval")
    _require(
        isinstance(ended.raised, ApprovalPendingError)
        or ended.returned(loop.says_paused),
        f"a call waits for approval, and the run {ended}",
    )
    _stopped(ended)
    _require(
        await ended.script.paused_in_store(),
        "the stored run no longer waits for the approval",
    )


async def lost_lease(loop: Loop, case: str) -> None:
    """A run another executor took over stops here instead of going on twice."""
    ended = await _run(loop, Script(fault="lease", point=_point(case)))
    _require(
        isinstance(ended.raised, CheckpointConflictError)
        or (ended.returned(loop.says_failed) and ended.script.started_after_fault == 0),
        f"another executor took the run, and this one {ended}",
    )


async def stop(loop: Loop, case: str) -> None:
    """An administrator's stop, met at any call, ends the run and says so."""
    healthy = await _healthy(loop)
    for position in range(healthy.model_calls if case == "model" else healthy.effects):
        script = Script(fault="stop", point=_point(case), position=position)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(get_run_control(), "stops", script)
            # Of its own task: a registered run is stopped by cancelling that.
            task = asyncio.ensure_future(_run(loop, script))
            await asyncio.wait({task})
        ended = Ended(script) if task.cancelled() else task.result()
        _require(
            task.cancelled()
            or isinstance(ended.raised, RunStoppedError)
            or ended.returned(loop.says_failed),
            f"the run was stopped at {case} call {position}, and it {ended}",
        )
        _stopped(ended)


async def cancellation(loop: Loop, case: str) -> None:
    """A cancelled run stops where it waits and starts nothing else."""
    healthy = await _healthy(loop)
    calls = healthy.model_calls if case == "model" else healthy.effects
    for position in range(calls):
        script = Script(fault="hang", point=_point(case), position=position)
        task = asyncio.ensure_future(_run(loop, script))
        async with asyncio.timeout(PATIENCE_SECONDS):
            await script.hanging.wait()
        for _ in range(_SETTLE):
            await asyncio.sleep(0)  # let what runs beside the stuck call get going
        script.strike_now()
        task.cancel()
        await asyncio.wait({task}, timeout=PATIENCE_SECONDS)
        _require(task.done(), "the run was still going after it was cancelled")
        if not task.cancelled():
            outcome = task.exception() or task.result()
            raise BrokenGuarantee(f"the cancelled run ended with {outcome!r:.300}")
        _stopped(Ended(script))


#: No ledger chosen yet, so the first use has to build the configured one.
_UNBUILT = object()


class _BrokenLedger:
    """A ledger whose database is down."""

    def __getattr__(self, _name: str) -> Callable[..., Awaitable[Any]]:
        async def unreachable(*_args: Any, **_options: Any) -> Any:
            raise ConnectionError("the ledger cannot be reached")

        return unreachable


async def _run_without_the_required_ledger(loop: Loop) -> Ended:
    """Run in a deployment that demands a durable ledger and has no Postgres."""
    configured = orchestration.get_orchestration_config()
    demanding = configured.model_copy(update={"tool_ledger": "postgres"})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(orchestration, "get_orchestration_config", lambda: demanding)
        patch.setattr(ledger_factory, "_postgres_enabled", lambda: False)
        return await _run(loop, Script(), _UNBUILT)


async def ledger(loop: Loop, case: str) -> None:
    """Effects are recorded, and a ledger that is down is handled as configured.

    ``recorded``: an effect leaves a row. ``unreachable``: the call is made once
    anyway, unrecorded. ``required``: with ``ORCHESTRATOR_TOOL_LEDGER=postgres``
    and no Postgres to hold it, nothing is called at all.
    """
    expected = (await _healthy(loop)).effects
    working = InMemoryToolLedger()
    if case == "required":
        ended = await _run_without_the_required_ledger(loop)
    else:
        ended = await _run(
            loop, Script(), working if case == "recorded" else _BrokenLedger()
        )
    if case == "required":
        _require(
            ended.script.effects == 0,
            f"{ended.script.effects} effect(s) ran without the ledger the "
            f"deployment requires; the run {ended}",
        )
        _require(
            ended.raised is not None or ended.returned(loop.says_failed),
            f"the required ledger is missing, and the run {ended}",
        )
        return
    _require(
        ended.raised is None and not ended.returned(loop.says_failed),
        f"the ledger is {case}, and the run {ended}",
    )
    _require(
        ended.script.effects == expected,
        f"{ended.script.effects} effect(s) instead of {expected}",
    )
    if case == "recorded":
        _require(
            len(working._entries) == expected,
            f"{len(working._entries)} of {expected} effect(s) were recorded",
        )


async def envelope(loop: Loop, case: str) -> None:
    """Text from outside reaches a prompt only inside its envelope."""
    if case == "failure":
        script = Script(fault="raise", point="tool", failure=HOSTILE)
    else:
        outside = None if case == "result" else case
        script = Script(output=HOSTILE, outside=outside)
    ended = await _run(loop, script)
    shown = list(script.prompts)
    if ended.raised is None:
        shown += loop.shows(ended.value)
    assert any(CANARY in text for text in shown), (
        f"the outside text never reached a prompt, so nothing was checked: {ended}"
    )
    for text in shown:
        bare = _ENVELOPE.sub("", text)
        at = bare.find(CANARY)
        _require(at < 0, f"outside its envelope: …{bare[max(0, at - 80) : at + 80]!r}…")


async def tool_failure(loop: Loop, case: str) -> None:
    """A failed tool call is reported as failed, to the model or to the caller.

    ``raise``: the tool raises. ``refuse``: it returns a failed ``SkillResult``.
    """
    fault = "raise" if case == "raise" else "refuse"
    ended = await _run(loop, Script(fault=fault, point="tool"))  # type: ignore[arg-type]
    _require(
        ended.raised is not None
        or ended.returned(loop.says_tool_failed)
        or loop.told_model(ended.script),
        f"the tool failed and nothing says so; the run {ended}",
    )


def _point(case: str) -> Point:
    return "model" if case == "model" else "tool"


@dataclass(frozen=True)
class Guarantee:
    """One promise, how it is checked and in which cases."""

    name: str
    check: Callable[[Loop, str], Awaitable[None]]
    cases: Callable[[Loop], tuple[str, ...]]


def _tool_only(*cases: str) -> Callable[[Loop], tuple[str, ...]]:
    return lambda loop: cases if "tool" in loop.points else ()


GUARANTEES: tuple[Guarantee, ...] = (
    Guarantee(
        "provider_failure",
        provider_failure,
        lambda loop: ("model",) if "model" in loop.points else (),
    ),
    Guarantee(
        "budget",
        budget,
        lambda loop: (
            *(loop.capped or loop.points),
            *(("iterations",) if loop.counts_steps else ()),
        ),
    ),
    Guarantee("approval", approval, _tool_only("tool")),
    Guarantee("lost_lease", lost_lease, lambda loop: loop.recorded),
    Guarantee("stop", stop, lambda loop: loop.points),
    Guarantee("cancellation", cancellation, lambda loop: loop.points),
    Guarantee("ledger", ledger, _tool_only("recorded", "unreachable", "required")),
    Guarantee("envelope", envelope, lambda loop: loop.outside_content),
    Guarantee("tool_failure", tool_failure, lambda loop: loop.tool_failures),
)

__all__ = ["GUARANTEES", "BrokenGuarantee", "Guarantee"]
