"""The evidence-collector registry: what a collector returns and where it registers.

A collector reads something the platform already knows and turns it into an
:class:`EvidenceDraft`. The registry is a seam, not a closed list: core ships no
collector of its own and runs none. A plugin that owns evidence registers its own
with :func:`register_evidence_collector` at ``initialize`` — core never imports a
plugin — and whatever consumes the registry reads :func:`registered_collectors`
and awaits each ``run``.

This module is deliberately independent of any consumer. It imports nothing but
the standard library, so whatever turns collected drafts into attestation
evidence can be replaced without taking the registry (and every plugin
registered against it) down with it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class EvidenceOutcome(str, Enum):
    """What the evidence shows about the control."""

    #: The control operated as described.
    OPERATED = "operated"
    #: A deviation: the control did not operate, or a check failed.
    EXCEPTION = "exception"
    #: Context an auditor wants to see, not a verdict.
    INFORMATIONAL = "informational"


@dataclass
class EvidenceDraft:
    """What a collector found, before the service stamps and stores it."""

    title: str
    summary: str
    outcome: EvidenceOutcome = EvidenceOutcome.OPERATED
    details: dict[str, Any] = field(default_factory=dict)


Collector = Callable[[], Awaitable[EvidenceDraft]]


@dataclass(frozen=True)
class CollectorSpec:
    """A registered collector and what it can speak to."""

    name: str
    description: str
    #: The criteria the evidence is relevant to (a hint for mapping controls).
    criteria: tuple[str, ...]
    run: Collector

    def to_dict(self) -> dict[str, Any]:
        """Describe the collector for an API response, without its callable.

        Returns:
            The name, the description and the criteria as a list; ``run`` is left
            out because a function does not serialize.
        """
        return {
            "name": self.name,
            "description": self.description,
            "criteria": list(self.criteria),
        }


_REGISTRY: dict[str, CollectorSpec] = {}


def register_evidence_collector(
    name: str, run: Collector, *, description: str, criteria: tuple[str, ...] = ()
) -> None:
    """Register (or replace) a collector. Safe to call at every start.

    Args:
        name: The name an operator links a control to.
        run: Async callable that reads the source and returns an
            :class:`EvidenceDraft`; it raises when it cannot run at all.
        description: What the collector looks at, shown next to its name.
        criteria: The criteria its evidence is relevant to (a mapping hint).
    """
    _REGISTRY[name] = CollectorSpec(name, description, criteria, run)


def registered_collectors() -> dict[str, CollectorSpec]:
    """Every registered collector, by name."""
    return dict(_REGISTRY)


__all__ = [
    "Collector",
    "CollectorSpec",
    "EvidenceDraft",
    "EvidenceOutcome",
    "register_evidence_collector",
    "registered_collectors",
]
