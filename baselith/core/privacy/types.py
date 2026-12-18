"""
Types for data-subject requests (GDPR access / portability / erasure).

A *subject* is identified by an opaque ``subject_id`` string; each
:class:`~baselith.core.privacy.provider.DataProvider` decides how that maps to its own
records (a user id, a conversation id, a tenant id, …). The framework aggregates
across providers — it does not assume a single global identity scheme.
"""

from __future__ import annotations

import time
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class PrivacyError(Exception):
    """Base error for the privacy/DSR subsystem."""


class SubjectExport(BaseModel):
    """The aggregated export bundle for a data subject (right to access)."""

    subject_id: str
    generated_at: float = Field(default_factory=time.time)
    # provider name -> that provider's exported records for the subject.
    data: dict[str, Any] = Field(default_factory=dict)
    # Providers left out of a tenant-limited export because they cannot limit
    # theirs to one tenant. Listed, never silently dropped: a bundle that omits
    # a provider without saying so reads as "nothing held there".
    skipped: list[str] = Field(default_factory=list)


class ErasureReport(BaseModel):
    """Per-provider record counts removed for a subject (right to erasure).

    A provider that raised is listed in ``failed`` and absent from ``erased``:
    reporting it as ``0`` would read as "nothing held there" while the data is
    still stored, which is the one answer an erasure request must never give.

    An erasure that a destruction hold stops reaches no provider: ``held`` names
    the holds, ``erased`` is empty and the request stays open. ``hold_check_failed``
    says the holds could not be read at all, which stops it the same way.
    """

    subject_id: str
    completed_at: float = Field(default_factory=time.time)
    erased: dict[str, int] = Field(default_factory=dict)
    failed: list[str] = Field(default_factory=list)
    held: list[str] = Field(default_factory=list)
    hold_check_failed: bool = False

    @property
    def total(self) -> int:
        return sum(self.erased.values())

    @property
    def deferred(self) -> bool:
        """True when a hold, or an unreadable hold source, stopped the erasure."""
        return bool(self.held) or self.hold_check_failed

    @property
    def complete(self) -> bool:
        """True only when no hold stopped it and every provider answered."""
        return not self.failed and not self.deferred


class RetentionReport(BaseModel):
    """Per-provider record counts purged by a retention sweep.

    A provider that raised is listed in ``failed`` (name to exception class,
    never its message, which can quote the row it stopped on) and absent from
    ``purged``: reporting it as ``0`` would read as "nothing had expired" while
    the expired data is still stored.
    """

    older_than_seconds: int
    completed_at: float = Field(default_factory=time.time)
    purged: dict[str, int] = Field(default_factory=dict)
    failed: dict[str, str] = Field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.purged.values())

    @property
    def complete(self) -> bool:
        """True only when every retention provider answered."""
        return not self.failed


class RectificationReport(BaseModel):
    """Per-provider record counts corrected for a subject (Art. 16)."""

    subject_id: str
    completed_at: float = Field(default_factory=time.time)
    corrections: dict[str, Any] = Field(default_factory=dict)
    rectified: dict[str, int] = Field(default_factory=dict)
    # Providers that hold data but cannot rectify it — Art. 19 obliges the
    # controller to communicate the rectification to each recipient, so a
    # provider that silently cannot comply must be visible, not omitted.
    unsupported: list[str] = Field(default_factory=list)
    # A provider that raised: it is also in ``rectified`` with 0 (the shape the
    # report always had), but 0 alone cannot tell "nothing to change" from "could
    # not change it", and the controller owes the second one to the subject.
    failed: list[str] = Field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(self.rectified.values())

    @property
    def complete(self) -> bool:
        """True when no provider failed and none was unable to rectify."""
        return not self.failed and not self.unsupported


class RestrictionReport(BaseModel):
    """Per-provider record counts restricted or released (Art. 18)."""

    subject_id: str
    restricted: bool
    completed_at: float = Field(default_factory=time.time)
    affected: dict[str, int] = Field(default_factory=dict)
    unsupported: list[str] = Field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(self.affected.values())


class ObjectionOutcome(str, Enum):
    """How an Art. 21 objection was resolved.

    Art. 21(1) lets the controller continue if it demonstrates compelling
    legitimate grounds overriding the subject's interests. Art. 21(2)/(3) admits
    no such override for direct marketing: the objection is absolute.
    """

    UPHELD = "upheld"
    OVERRIDDEN = "overridden"
    PENDING = "pending"


class ObjectionRecord(BaseModel):
    """A recorded Art. 21 objection to processing and its resolution."""

    subject_id: str
    #: What the subject objected to (the processing purpose or activity).
    processing: str = ""
    direct_marketing: bool = False
    outcome: ObjectionOutcome = ObjectionOutcome.PENDING
    #: Art. 21(1): the compelling legitimate grounds, when the objection is
    #: overridden. Required — an override with no stated grounds is not one.
    override_grounds: str | None = None
    received_at: float = Field(default_factory=time.time)
    resolved_at: float | None = None
    restriction: RestrictionReport | None = None
