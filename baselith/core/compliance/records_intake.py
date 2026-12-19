"""The records-request intake seam: a person asks to see their records, through a plugin.

A regime can give a person the right to inspect what an institution keeps about
them, and oblige the institution to answer within a fixed time counted **from
receipt**. The register that keeps that clock is a plugin of its own (the
compliance console). The person, though, is not in the console: they are inside
whichever plugin they use every day, and a right that has to be exercised by
writing to an office is a right most people do not exercise.

This module is the door between the two. A plugin that serves the person calls
:func:`submit_records_request`; whatever keeps the register registers an *intake*
for the regime at ``initialize``. Core stores nothing, names no regime and
imports neither side, so a checkout without a register has no intake and the
question simply cannot be asked.

Why this is a seam and not an event. The event bus delivers to every subscriber
and swallows what they raise: a handler that fails leaves the emitter told
nothing. A person who pressed "request my records" would see success while no
request existed, and the institution's clock would never start. Here the call is
awaited and its failure is the caller's:

* The **institution is never an argument.** It is the tenant the platform
  resolved for the signed-in caller (:func:`~baselith.core.context.get_tenant_or_default`),
  so a plugin cannot open a request in another institution's register.
* The **subject is the caller's to state and the plugin's to get right.** The
  plugin passes the id of the person who is signed in, never one taken from a
  request body; the seam only checks that it is present and bounded.
* Anything that stops the register answering -- no intake registered, a store
  that raises, a timeout -- is :class:`IntakeUnavailable`, never a quiet success
  and never a made-up receipt. The plugin tells the person the request was *not*
  received and where else to send it.

A receipt carries what the person is entitled to see about their own request --
its state, its dates, whether it is overdue -- and nothing the institution wrote
about it for itself (the notes of the people who handled it).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from baselith.core.context import get_tenant_or_default
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

#: How long an intake may take. A request that cannot be recorded in this time is
#: reported as not received rather than left pending on a screen.
INTAKE_TIMEOUT_SECONDS = 10.0

#: Bounds on what a caller may pass; a longer value is a bug, not a request.
SUBJECT_MAX = 200
CHANNEL_MAX = 50

#: The most requests of one person an intake is asked to list.
LIST_LIMIT = 50


class IntakeUnavailable(RuntimeError):
    """The register could not take (or list) the request.

    ``reason`` is a short machine label (``no_intake``, ``timeout``, ``failed``),
    never the text of the underlying error, which can quote a row.
    """

    def __init__(self, reason: str) -> None:
        """Create the error with its machine ``reason``."""
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class RecordsRequestReceipt:
    """What a person may see about one of their own requests.

    Attributes:
        request_id: The register's reference for the request.
        regime: The regime whose register holds it (``"ferpa"``).
        status: The register's own state label (``received``, ``verified``,
            ``fulfilled``, ``refused``, ``withdrawn`` for FERPA).
        is_open: Whether the request is still outstanding.
        received_at: When the clock started.
        due_at: When the institution's time to answer ends.
        overdue: Whether that time ended before the request closed.
        identity_confirmed: Whether the institution has confirmed who asked.
        closed_at: When the request was closed, if it was.
        already_open: On a submission: an earlier request of this person was still
            outstanding, so no second one was opened and this is that one.
    """

    request_id: str
    regime: str
    status: str
    is_open: bool
    received_at: datetime
    due_at: datetime
    overdue: bool = False
    identity_confirmed: bool = False
    closed_at: datetime | None = None
    already_open: bool = False

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready form for an API."""
        return {
            "request_id": self.request_id,
            "regime": self.regime,
            "status": self.status,
            "is_open": self.is_open,
            "received_at": self.received_at.isoformat(),
            "due_at": self.due_at.isoformat(),
            "overdue": self.overdue,
            "identity_confirmed": self.identity_confirmed,
            "closed_at": self.closed_at.isoformat() if self.closed_at else None,
            "already_open": self.already_open,
        }


class RecordsIntake(Protocol):
    """What a register offers the plugins that serve the person."""

    async def submit(
        self, tenant_id: str, subject_id: str, *, channel: str, actor: str
    ) -> RecordsRequestReceipt:
        """Record a request of ``subject_id`` to ``tenant_id``'s register.

        Returns the request that is now outstanding: a new one, or -- with
        ``already_open`` set -- the one this person already had.
        """

    async def requests_of(
        self, tenant_id: str, subject_id: str
    ) -> Sequence[RecordsRequestReceipt]:
        """The requests ``subject_id`` made to ``tenant_id``, newest first."""


_INTAKES: dict[str, RecordsIntake] = {}


def register_records_intake(regime: str, intake: RecordsIntake) -> None:
    """Register (or replace) the intake of a regime. Safe to call at every start.

    Register it only once the register can answer: an intake that cannot is
    reported to the person as "not received", which is the truth but not a
    service.
    """
    _INTAKES[regime] = intake


def unregister_records_intake(regime: str) -> None:
    """Remove the intake of ``regime``. Does nothing when none is registered."""
    _INTAKES.pop(regime, None)


def registered_records_intakes() -> tuple[str, ...]:
    """The regimes that have an intake, in registration order."""
    return tuple(_INTAKES)


def records_intake_available(regime: str) -> bool:
    """Whether a request of ``regime`` can be submitted here (no I/O).

    A true answer means an intake is registered, not that its store is up: only a
    submission proves that.
    """
    return regime in _INTAKES


def reset_records_intake() -> None:
    """Forget every intake (tests)."""
    _INTAKES.clear()


def _subject(subject_id: str) -> str:
    cleaned = (subject_id or "").strip()
    if not cleaned or len(cleaned) > SUBJECT_MAX:
        raise ValueError(f"a subject is 1 to {SUBJECT_MAX} characters")
    return cleaned


async def _ask[T](regime: str, what: str, call: Awaitable[T]) -> T:
    """Await one intake call; fold every way of not answering into one error."""
    try:
        return await asyncio.wait_for(call, INTAKE_TIMEOUT_SECONDS)
    except TimeoutError as exc:
        logger.error("records_intake_timeout", extra={"regime": regime, "call": what})
        raise IntakeUnavailable("timeout") from exc
    except Exception as exc:
        logger.error(
            "records_intake_failed",
            extra={"regime": regime, "call": what, "error": type(exc).__name__},
        )
        raise IntakeUnavailable("failed") from exc


async def submit_records_request(
    regime: str, subject_id: str, *, channel: str, actor: str
) -> RecordsRequestReceipt:
    """Open a request of ``subject_id`` in the register of ``regime``.

    Args:
        regime: The regime's identifier (``"ferpa"``).
        subject_id: The person, by the id the data providers know them by. The
            caller states the signed-in user's id and never a value from a body.
        channel: Where it came from -- the plugin's registry name -- so the
            register can show that the person asked in the product they use.
        actor: Who pressed the button (the signed-in user's id).

    Returns:
        The receipt of the request now outstanding.

    Raises:
        ValueError: ``subject_id`` is empty or too long.
        IntakeUnavailable: No intake is registered, or it did not answer. The
            request was **not** received.
    """
    who = _subject(subject_id)
    via = (channel or "").strip()[:CHANNEL_MAX]
    intake = _INTAKES.get(regime)
    if intake is None:
        raise IntakeUnavailable("no_intake")
    return await _ask(
        regime,
        "submit",
        intake.submit(get_tenant_or_default(), who, channel=via, actor=actor),
    )


async def records_requests_of(
    regime: str, subject_id: str
) -> tuple[RecordsRequestReceipt, ...]:
    """The requests ``subject_id`` made in the register of ``regime``, newest first.

    Raises:
        ValueError: ``subject_id`` is empty or too long.
        IntakeUnavailable: No intake is registered, or it did not answer.
    """
    who = _subject(subject_id)
    intake = _INTAKES.get(regime)
    if intake is None:
        raise IntakeUnavailable("no_intake")
    found = await _ask(
        regime, "requests_of", intake.requests_of(get_tenant_or_default(), who)
    )
    return tuple(found)[:LIST_LIMIT]


__all__ = [
    "CHANNEL_MAX",
    "INTAKE_TIMEOUT_SECONDS",
    "IntakeUnavailable",
    "LIST_LIMIT",
    "RecordsIntake",
    "RecordsRequestReceipt",
    "SUBJECT_MAX",
    "records_intake_available",
    "records_requests_of",
    "register_records_intake",
    "registered_records_intakes",
    "reset_records_intake",
    "submit_records_request",
    "unregister_records_intake",
]
