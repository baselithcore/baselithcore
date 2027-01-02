"""Destruction holds: a record that some data must not be destroyed yet.

A regime can oblige an institution to keep what it holds while a request about
that data is open (a person asked to inspect their records, a record is
contested). The privacy subsystem destroys data in two ways it cannot tell apart
from the outside: an erasure for one subject and a retention sweep over
everything. This module is the single question both ask before they destroy:
*is anything held?*

Core stores no hold and does not know why one exists. Whatever keeps the
requests registers a *source* here at ``initialize`` -- a coroutine that answers
a :class:`HoldQuery` with the holds that match -- and unregisters it at
shutdown. Core never imports such a plugin, so a checkout without one has no
source and nothing is ever held.

Three answers, and the difference between them is the point:

* :attr:`HoldStatus.NONE` -- no source is registered. Nothing can be held; the
  caller proceeds exactly as it did before this seam existed.
* :attr:`HoldStatus.OK` -- every source answered; ``holds`` says what is held.
* :attr:`HoldStatus.UNAVAILABLE` -- a source is registered and did not answer
  (it raised or timed out). The caller must treat **everything** as held: an
  institution that cannot tell whether a request is open must not destroy the
  data the request is about.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import Enum

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

#: Joins a tenant and a subject in a key (the unit separator, ``chr(31)`` in SQL).
_KEY_SEPARATOR = "\x1f"

#: How long a source may take. A hung store must not hang a sweep for ever; a
#: source that does not answer in time counts as unavailable.
SOURCE_TIMEOUT_SECONDS = 10.0


class HoldStatus(str, Enum):
    """Whether the question about holds could be answered."""

    NONE = "none"
    OK = "ok"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class DestructionHold:
    """One thing that must not be destroyed yet.

    Attributes:
        hold_id: Opaque reference the source can resolve (never personal data).
        tenant_id: The institution whose records are held.
        subject_id: The subject, spelled the way the data-subject service and
            the providers spell it (the platform user id).
        reason: A short machine label for why (``"ferpa.inspection"``).
    """

    hold_id: str
    tenant_id: str
    subject_id: str
    reason: str = ""


@dataclass(frozen=True)
class HoldQuery:
    """What a caller wants to know. ``None`` means "any"."""

    tenant_id: str | None = None
    subject_id: str | None = None

    def matches(self, hold: DestructionHold) -> bool:
        """Whether ``hold`` answers this query (a source may over-return)."""
        if self.tenant_id is not None and hold.tenant_id != self.tenant_id:
            return False
        return self.subject_id is None or hold.subject_id == self.subject_id


#: A source answers a query with the holds that match it. It may raise.
HoldSource = Callable[[HoldQuery], Awaitable[Sequence[DestructionHold]]]

_SOURCES: dict[str, HoldSource] = {}


@dataclass(frozen=True)
class HoldReport:
    """The answer to one query."""

    status: HoldStatus
    holds: tuple[DestructionHold, ...] = ()

    @property
    def unavailable(self) -> bool:
        """A source did not answer: treat everything as held."""
        return self.status is HoldStatus.UNAVAILABLE

    def blocks(self, subject_id: str, tenant_id: str | None = None) -> bool:
        """Whether destroying ``subject_id``'s data (in ``tenant_id``) must wait."""
        if self.unavailable:
            return True
        return any(
            h.subject_id == subject_id
            and (tenant_id is None or h.tenant_id == tenant_id)
            for h in self.holds
        )

    def subjects(self, tenant_id: str | None = None) -> frozenset[str]:
        """The subjects held, in one tenant or in all of them."""
        return frozenset(
            h.subject_id
            for h in self.holds
            if tenant_id is None or h.tenant_id == tenant_id
        )

    def keys(self) -> list[str]:
        """What a ``DELETE`` compares its rows with, to leave out the held ones.

        One key per hold, ``tenant chr(31) subject``, and one per tenant that has
        any, ``tenant chr(31)``: the key of a row that names no subject. Nobody can
        say such a row is not about the person held, so it waits with the others.
        """
        keys = {f"{h.tenant_id}{_KEY_SEPARATOR}{h.subject_id}" for h in self.holds}
        keys |= {f"{h.tenant_id}{_KEY_SEPARATOR}" for h in self.holds}
        return sorted(keys)

    @property
    def hold_ids(self) -> tuple[str, ...]:
        """The references of every hold, sorted and de-duplicated."""
        return tuple(sorted({h.hold_id for h in self.holds}))


def register_hold_source(name: str, source: HoldSource) -> None:
    """Register (or replace) a source of destruction holds.

    Safe to call at every start. Register it only once its store can answer: a
    registered source that cannot is reported as unavailable, which blocks
    every destruction.
    """
    _SOURCES[name] = source


def unregister_hold_source(name: str) -> None:
    """Remove a source. Does nothing when the name is not registered."""
    _SOURCES.pop(name, None)


def registered_hold_sources() -> tuple[str, ...]:
    """The names of the registered sources, in registration order."""
    return tuple(_SOURCES)


async def active_holds(
    *, tenant_id: str | None = None, subject_id: str | None = None
) -> HoldReport:
    """Ask every source what is held for ``tenant_id`` and ``subject_id``.

    Never raises. A source that raises or times out makes the whole report
    :attr:`HoldStatus.UNAVAILABLE`; the log names the source and the exception
    class, never its message, which can quote a row.
    """
    if not _SOURCES:
        return HoldReport(HoldStatus.NONE)
    query = HoldQuery(tenant_id=tenant_id, subject_id=subject_id)
    found: list[DestructionHold] = []
    for name, source in list(_SOURCES.items()):
        try:
            answer = await asyncio.wait_for(source(query), SOURCE_TIMEOUT_SECONDS)
        except Exception as exc:
            logger.error(
                "privacy_hold_source_failed",
                extra={"source": name, "error": type(exc).__name__},
            )
            return HoldReport(HoldStatus.UNAVAILABLE)
        found.extend(h for h in answer if query.matches(h))
    return HoldReport(HoldStatus.OK, tuple(found))


class HoldsUnavailableError(RuntimeError):
    """The holds could not be read, so nothing may be destroyed."""


async def held_keys() -> list[str]:
    """The :meth:`HoldReport.keys` of every hold, for a sweep over all tenants.

    Empty when nothing is held.

    Raises:
        HoldsUnavailableError: A source did not answer. The sweep must delete
            nothing and report a failure.
    """
    report = await active_holds()
    if report.unavailable:
        raise HoldsUnavailableError(
            "destruction holds could not be read; nothing purged"
        )
    return report.keys()


__all__ = [
    "SOURCE_TIMEOUT_SECONDS",
    "DestructionHold",
    "HoldQuery",
    "HoldReport",
    "HoldSource",
    "HoldStatus",
    "HoldsUnavailableError",
    "active_holds",
    "held_keys",
    "register_hold_source",
    "registered_hold_sources",
    "unregister_hold_source",
]
