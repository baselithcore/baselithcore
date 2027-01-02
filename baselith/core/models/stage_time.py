"""How much time each stage of a fallback chain gets.

A chain has one wall-clock budget. Handing all of it to the first stage means
a provider that hangs leaves nothing for the one behind it, so the chain ends
in a timeout although a healthy provider was configured. :class:`StageClock`
divides the time that is left among the stages that can still answer.

Shared by :class:`~baselith.core.models.fallback.FallbackChain` and by the text
stream, which applies the same limits to the wait for its first chunk.
"""

from __future__ import annotations

import time
from contextlib import AbstractAsyncContextManager

from baselith.core.resilience.dependency_timeout import dependency_timeout

__all__ = ["MIN_STAGE_SECONDS", "StageClock", "stage_share"]

#: A stage that others can follow still gets this long, so a slow model is not
#: cut off for the sake of a long chain. Half the time left is the ceiling.
MIN_STAGE_SECONDS = 30.0


def stage_share(left: float, stages_left: int) -> float:
    """Seconds the next stage may take, leaving time for those after it.

    An equal part of the time left, raised to :data:`MIN_STAGE_SECONDS` when
    the chain is long, and never more than half while another stage can follow.
    The last stage gets everything.

    Args:
        left: Seconds left in the chain budget.
        stages_left: Stages that can still run, the next one included.
    """
    if stages_left <= 1:
        return left
    return max(left / stages_left, min(MIN_STAGE_SECONDS, left / 2))


class StageClock:
    """Time accounting for one run of a fallback chain. Starts when created."""

    def __init__(
        self,
        stages: int,
        *,
        stage_seconds: float | None = None,
        total_seconds: float | None = None,
        share_seconds: float | None = None,
    ) -> None:
        """Args:
        stages: How many stages the chain has.
        stage_seconds: Explicit limit per stage. Takes the place of the share.
        total_seconds: Wall-clock budget of the whole chain.
        share_seconds: Time to divide among the stages that have no explicit
            limit. ``None`` leaves them bounded by *total_seconds* only.
        """
        self._started = time.monotonic()
        self._stage_seconds = stage_seconds
        self._total_seconds = total_seconds
        self._share_seconds = share_seconds
        # Below this a cut says more about the chain running late than about
        # the provider that was running at the time. A tenth of slack covers
        # the moments already gone when a stage's share is computed.
        self._fair_seconds = 0.9 * (
            MIN_STAGE_SECONDS
            if total_seconds is None
            else min(MIN_STAGE_SECONDS, total_seconds / stages)
        )

    def remaining(self) -> float | None:
        """Seconds left in the chain budget, or ``None`` when unbounded."""
        if self._total_seconds is None:
            return None
        return self._total_seconds - (time.monotonic() - self._started)

    def seconds_for(
        self, stages_left: int, explicit: float | None = None
    ) -> float | None:
        """The limit for the next stage, or ``None`` when it has none.

        Args:
            stages_left: Stages that can still run, the next one included.
            explicit: A limit set for this stage alone.
        """
        own = explicit if explicit is not None else self._stage_seconds
        if own is None and self._share_seconds is not None and stages_left > 1:
            left = self._share_seconds - (time.monotonic() - self._started)
            own = stage_share(left, stages_left) if left > 0 else None
        remaining = self.remaining()
        if own is None or remaining is None:
            return remaining if own is None else own
        return min(own, remaining)

    def limit(
        self,
        stages_left: int,
        explicit: float | None = None,
        *,
        while_producing: bool = False,
    ) -> AbstractAsyncContextManager[None]:
        """The time limit to run the next stage under.

        The limit restarts when a provider reports that an answer is arriving
        (:func:`~baselith.core.resilience.dependency_timeout.restart_dependency_timeout`),
        up to the end of the chain budget.

        Running over counts against the provider's circuit breaker when the
        stage had a fair amount of time: its explicit limit in full, or at
        least a normal share of the chain. A stage started with the few seconds
        its predecessors left is cut off without being blamed for it.

        Args:
            stages_left: Stages that can still run, the next one included.
            explicit: A limit set for this stage alone.
            while_producing: Let a stage whose answer is arriving outlive the
                chain budget. For a stream, which the caller is reading.
        """
        seconds = self.seconds_for(stages_left, explicit)
        own = explicit if explicit is not None else self._stage_seconds
        fair = seconds is None or seconds == own or seconds >= self._fair_seconds
        return dependency_timeout(
            seconds,
            counts=fair,
            at_most=None if while_producing else self.remaining(),
        )
