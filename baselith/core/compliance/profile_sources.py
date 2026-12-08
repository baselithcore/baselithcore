"""The profile-requirement registry: who may add to what a posture demands.

A compliance profile (:mod:`baselith.core.compliance.profile`) names a regulatory
posture and lists the settings it requires. Core lists only the settings of what
core provides: the audit trail, the privacy and incident subsystems, the
transparency disclosures and the AI-system inventory. A posture is not a promise
about obligations nothing in this package backs, and it must not ask an operator
to set a variable that no module reads.

Whatever provides further obligations (a plugin that keeps its own records, for
example) registers a *source* here at ``initialize``: a function that receives the
profile being evaluated and returns the :class:`Requirement` objects that profile
imposes on it, or none. Core never imports such a plugin, and the profile report
is the one place the operator reads the whole posture.

This module imports nothing from the profile module at run time, so the registry
can be loaded and filled before the profile is evaluated, and replaced without
taking either down.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from baselith.core.compliance.profile import ComplianceProfile, Requirement

#: Given the profile under evaluation, the requirements a source adds for it.
RequirementSource = Callable[["ComplianceProfile"], "Sequence[Requirement]"]

_SOURCES: dict[str, RequirementSource] = {}


def register_profile_requirements(name: str, source: RequirementSource) -> None:
    """Register (or replace) a source of profile requirements.

    Safe to call at every start. A source is asked once per evaluation, with the
    profile being evaluated; it returns an empty sequence for a profile it has
    nothing to say about. It is never asked for the ``off`` profile.

    A source that raises does not disappear from the report: the profile shows a
    gap naming the source, so a posture nobody could evaluate never reads as met.

    Args:
        name: Who contributes. Registering a name again replaces its source.
        source: Maps a profile to the requirements it imposes on this source.
    """
    _SOURCES[name] = source


def unregister_profile_requirements(name: str) -> None:
    """Remove a source. Does nothing when the name is not registered."""
    _SOURCES.pop(name, None)


def registered_profile_sources() -> dict[str, RequirementSource]:
    """Every registered source, by name, in registration order."""
    return dict(_SOURCES)


__all__ = [
    "RequirementSource",
    "register_profile_requirements",
    "registered_profile_sources",
    "unregister_profile_requirements",
]
