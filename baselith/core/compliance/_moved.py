"""Names that are leaving ``baselith.core.compliance``, and the warning that says so.

The governance artefacts (technical documentation, risk management, instructions
for use, FRIA, DPIA, ROPA, the post-market plan and the review sweep) and the
SOC 2 readiness package are being removed from core. The removal follows the
deprecation policy (``mkdocs-site/docs/advanced/api-stability.md``): this
release announces it, the next MINOR deletes it, and in between every old import
keeps working and returns the very same object.

Two package ``__init__`` modules route their leaving names through here.
Because a leaving name is never bound in the package namespace, each access
reaches the module ``__getattr__`` built by :func:`moved_getattr` and warns;
the names that stay are ordinary eager imports and never come this way, so the
package import itself is silent. Importing a *submodule* (``...compliance.documents``)
does not warn either: the warning is about the package-level path, which is the
one that is going.

The tables name each defining module with its full dotted path, so the release
that removes the names deletes rows here and nothing else.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable, Mapping
from importlib import import_module
from typing import Any, Final

from baselith.core.stability import _deprecation_message

__all__ = ["MOVED", "MOVED_SOC2", "moved_getattr", "resolve_moved"]

#: Release that announces the removal, and the one that carries it out.
SINCE: Final = "1.6"
REMOVED_IN: Final = "1.7"

PACKAGE: Final = "baselith.core.compliance"
SOC2_PACKAGE: Final = "baselith.core.compliance.soc2"

#: Where the evidence-collector registry lives, independent of ``soc2``.
SEAM_MODULE: Final = "baselith.core.compliance.evidence"

#: ``name -> defining module`` for the names leaving ``baselith.core.compliance``.
MOVED: Final[Mapping[str, str]] = {
    # Art. 11 / Annex IV
    "AnnexIVSection": "baselith.core.compliance.annex_iv",
    "TechnicalDocumentation": "baselith.core.compliance.annex_iv",
    "draft_from_system": "baselith.core.compliance.annex_iv",
    "TechnicalDocumentationService": "baselith.core.compliance.documents",
    "get_technical_documentation_service": "baselith.core.compliance.documents",
    # Art. 9
    "HarmCategory": "baselith.core.compliance.risk_management",
    "IdentifiedRisk": "baselith.core.compliance.risk_management",
    "RiskLikelihood": "baselith.core.compliance.risk_management",
    "RiskManagementSystem": "baselith.core.compliance.risk_management",
    "RiskSeverity": "baselith.core.compliance.risk_management",
    "RiskTreatment": "baselith.core.compliance.risk_management",
    "RiskManagementService": "baselith.core.compliance.artefact_services",
    "get_risk_management_service": "baselith.core.compliance.artefact_services",
    # Art. 13
    "InstructionsForUse": "baselith.core.compliance.instructions",
    "draft_instructions": "baselith.core.compliance.instructions",
    "InstructionsService": "baselith.core.compliance.artefact_services",
    "get_instructions_service": "baselith.core.compliance.artefact_services",
    # Art. 27
    "FriaRisk": "baselith.core.compliance.fria",
    "FundamentalRightsImpactAssessment": "baselith.core.compliance.fria",
    "FriaService": "baselith.core.compliance.documents",
    "get_fria_service": "baselith.core.compliance.documents",
    # GDPR Art. 35/36
    "DataProtectionImpactAssessment": "baselith.core.compliance.dpia",
    "DpiaRisk": "baselith.core.compliance.dpia",
    "DpiaTrigger": "baselith.core.compliance.dpia",
    "DpiaService": "baselith.core.compliance.artefact_services",
    "get_dpia_service": "baselith.core.compliance.artefact_services",
    # GDPR Art. 30
    "InternationalTransfer": "baselith.core.compliance.ropa",
    "LawfulBasis": "baselith.core.compliance.ropa",
    "ProcessingActivity": "baselith.core.compliance.ropa",
    "ProcessingRole": "baselith.core.compliance.ropa",
    "RopaService": "baselith.core.compliance.documents",
    "get_ropa_service": "baselith.core.compliance.documents",
    # Art. 72
    "MonitoringMetric": "baselith.core.compliance.post_market",
    "PostMarketMonitoringPlan": "baselith.core.compliance.post_market",
    "PostMarketObservation": "baselith.core.compliance.post_market",
    "PostMarketService": "baselith.core.compliance.post_market_service",
    "PostMarketStore": "baselith.core.compliance.post_market_service",
    "InMemoryPostMarketStore": "baselith.core.compliance.post_market_service",
    "get_post_market_service": "baselith.core.compliance.post_market_service",
    "reset_post_market_service": "baselith.core.compliance.post_market_service",
    "ComplianceReviewScheduler": "baselith.core.compliance.review_sweep",
    "sweep_summary": "baselith.core.compliance.review_sweep",
    # Lifecycle
    "reset_document_services": "baselith.core.compliance.documents",
    "reset_artefact_services": "baselith.core.compliance.artefact_services",
}

#: ``name -> defining submodule`` for every public name of
#: ``baselith.core.compliance.soc2``.
MOVED_SOC2: Final[Mapping[str, str]] = {
    # Criteria catalogue
    "CRITERIA": "baselith.core.compliance.soc2.catalogue",
    "Criterion": "baselith.core.compliance.soc2.catalogue",
    "criteria_for": "baselith.core.compliance.soc2.catalogue",
    "is_known": "baselith.core.compliance.soc2.catalogue",
    # Evidence collectors (the registry itself lives in the seam)
    "CollectorSpec": "baselith.core.compliance.soc2.collectors",
    "EvidenceDraft": "baselith.core.compliance.soc2.collectors",
    "register_evidence_collector": "baselith.core.compliance.soc2.collectors",
    "registered_collectors": "baselith.core.compliance.soc2.collectors",
    # Auditor's package
    "DISCLAIMER": "baselith.core.compliance.soc2.package",
    "build_package": "baselith.core.compliance.soc2.package",
    "render_markdown": "baselith.core.compliance.soc2.package",
    # Persistence
    "InMemorySoc2Store": "baselith.core.compliance.soc2.persistence",
    "RecordExistsError": "baselith.core.compliance.soc2.persistence",
    "Soc2Store": "baselith.core.compliance.soc2.persistence",
    "SQLiteSoc2Store": "baselith.core.compliance.soc2.persistence",
    # Readiness
    "STATUS_RANK": "baselith.core.compliance.soc2.readiness",
    "ControlReadiness": "baselith.core.compliance.soc2.readiness",
    "CriterionReadiness": "baselith.core.compliance.soc2.readiness",
    "assess_control": "baselith.core.compliance.soc2.readiness",
    "assess_scope": "baselith.core.compliance.soc2.readiness",
    "summarise": "baselith.core.compliance.soc2.readiness",
    # Service
    "CollectionReport": "baselith.core.compliance.soc2.service",
    "Soc2NotFoundError": "baselith.core.compliance.soc2.service",
    "Soc2Service": "baselith.core.compliance.soc2.service",
    "Soc2ValidationError": "baselith.core.compliance.soc2.service",
    "canonical_sha256": "baselith.core.compliance.soc2.service",
    "get_soc2_service": "baselith.core.compliance.soc2.service",
    "reset_soc2_service": "baselith.core.compliance.soc2.service",
    "starter_controls": "baselith.core.compliance.soc2.starter",
    # Types
    "FREQUENCY_DAYS": "baselith.core.compliance.soc2.types",
    "AttestationType": "baselith.core.compliance.soc2.types",
    "ControlFrequency": "baselith.core.compliance.soc2.types",
    "EvidenceKind": "baselith.core.compliance.soc2.types",
    "EvidenceOutcome": "baselith.core.compliance.soc2.types",
    "Soc2Control": "baselith.core.compliance.soc2.types",
    "Soc2Evidence": "baselith.core.compliance.soc2.types",
    "Soc2Scope": "baselith.core.compliance.soc2.types",
    "TrustCategory": "baselith.core.compliance.soc2.types",
}

#: The names ``soc2`` re-exports from the seam. Reading one through ``soc2``
#: says where it lives on its own.
_SEAM_NAMES_VIA_SOC2: Final = frozenset(
    {
        "CollectorSpec",
        "EvidenceDraft",
        "EvidenceOutcome",
        "register_evidence_collector",
        "registered_collectors",
    }
)

#: ``RecordExistsError`` is the same object in ``soc2.persistence`` and in
#: ``baselith.core.compliance.persistence``, where it stays.
_PERSISTENCE_MODULE: Final = "baselith.core.compliance.persistence"

_TABLES: Final[Mapping[str, Mapping[str, str]]] = {
    PACKAGE: MOVED,
    SOC2_PACKAGE: MOVED_SOC2,
}


def _alternative(package: str, name: str) -> str | None:
    """What replaces *name* when read through *package*, if anything does."""
    if package == SOC2_PACKAGE:
        if name in _SEAM_NAMES_VIA_SOC2:
            return SEAM_MODULE
        if name == "RecordExistsError":
            return _PERSISTENCE_MODULE
    return None


def resolve_moved(package: str, name: str, *, alternative: str | None = None) -> Any:
    """Return a leaving name's object and warn that its package-level path is going.

    Meant to be called from a package's module ``__getattr__`` (see
    :func:`moved_getattr`): the warning is attributed to the line that read the
    name, two frames up.

    Args:
        package: The package the name was read from,
            ``"baselith.core.compliance"`` or ``"baselith.core.compliance.soc2"``.
        name: The public name being read.
        alternative: Dotted name of the replacement, when there is one; it ends
            the warning with ``use <alternative> instead``.

    Returns:
        The object, exactly as its defining module exports it.

    Raises:
        ValueError: *package* is not one of the two packages above.
        AttributeError: *name* is not a leaving name of *package*.
    """
    try:
        table = _TABLES[package]
    except KeyError:
        raise ValueError(f"no moved names are tracked for {package!r}") from None
    module = table.get(name)
    if module is None:
        raise AttributeError(f"module {package!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    warnings.warn(
        _deprecation_message(f"{package}.{name}", SINCE, REMOVED_IN, alternative),
        DeprecationWarning,
        stacklevel=3,
    )
    return value


def moved_getattr(package: str) -> Callable[[str], Any]:
    """Build the module ``__getattr__`` of a package with leaving names.

    A leaving name resolves through :func:`resolve_moved`, with a warning each
    time it is read. Anything else is tried as a submodule, as the eager imports
    this replaces bound every submodule they imported as a side effect, and is
    otherwise a plain ``AttributeError``: ``hasattr`` and
    ``from baselith.core.compliance import persistence`` keep working.

    Args:
        package: The package's own ``__name__``.

    Returns:
        A function to assign to the package's ``__getattr__``.
    """
    table = _TABLES[package]

    def __getattr__(name: str) -> Any:
        if name in table:
            return resolve_moved(package, name, alternative=_alternative(package, name))
        submodule = f"{package}.{name}"
        try:
            return import_module(submodule)
        except ModuleNotFoundError as exc:
            # Only "there is no such submodule" means "no such attribute"; a
            # submodule that exists but fails to import must say why.
            if exc.name is None or not (
                exc.name == submodule or submodule.startswith(f"{exc.name}.")
            ):
                raise
            raise AttributeError(
                f"module {package!r} has no attribute {name!r}"
            ) from None

    return __getattr__
