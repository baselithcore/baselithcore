"""AI-governance subsystem — the AI Act obligations that attach to a *system*.

The incident and transparency subsystems cover events and disclosures. This one
covers the thing they attach to: **which AI systems do we operate, in which risk
category, under which role** — and whether the deployment is configured for the
posture it claims.

| Module | Regulatory anchor |
| ------ | ----------------- |
| :mod:`~baselith.core.compliance.types` | Art. 3 roles, Art. 6 risk tiers, Annex I/III, conformity record |
| :mod:`~baselith.core.compliance.prohibited` | Art. 5 prohibited practices, screened and audited |
| :mod:`~baselith.core.compliance.classification` | Art. 6 classification with the Art. 6(3) derogation logic |
| :mod:`~baselith.core.compliance.registry` | The inventory, Art. 49 registration tracking |
| :mod:`~baselith.core.compliance.profile` | The declared regulatory posture, checked against the configuration |
| :mod:`~baselith.core.compliance.profile_sources` | The seam through which a plugin adds to what a posture requires |
| :mod:`~baselith.core.compliance.evidence` | The evidence-collector seam a plugin registers against |
| :mod:`~baselith.core.compliance.records_policy` | The seam through which an institution's records policy reaches a plugin |
| :mod:`~baselith.core.compliance.records_intake` | The door through which a person asks, from the plugin they use, to see their records |
| :mod:`~baselith.core.compliance.egress` | Where a call to a model can go, and whether that policy lets it |
| :mod:`~baselith.core.compliance.persistence` | The public SQLite JSON-store base and the inventory store |

Opt-in via ``COMPLIANCE_ENABLED``; domain-agnostic infrastructure, so it lives
in the Sacred Core.

The governance artefacts that used to sit beside the inventory — technical
documentation, risk management, instructions for use, the FRIA, the DPIA, the
record of processing, the post-market plan and the review sweep, with their
services — and the SOC 2 readiness package were removed in 1.7; no replacement
is shipped in this package. Reading one of their names from here raises an
:class:`AttributeError` that says so.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from baselith.core.compliance.classification import (
    ClassificationResult,
    classify_system,
    obligations_for,
)
from baselith.core.compliance.evidence import (
    CollectorSpec,
    EvidenceDraft,
    EvidenceOutcome,
    register_evidence_collector,
    registered_collectors,
)
from baselith.core.compliance.profile import (
    ComplianceProfile,
    ComplianceProfileError,
    ProfileReport,
    Requirement,
    enforce_profile,
    evaluate_profile,
)
from baselith.core.compliance.profile_sources import (
    register_profile_requirements,
    registered_profile_sources,
    unregister_profile_requirements,
)
from baselith.core.compliance.prohibited import (
    ProhibitedPractice,
    ProhibitedPracticeError,
    ProhibitionScreening,
    enforce_practices,
    screen_practices,
)
from baselith.core.compliance.records_intake import (
    IntakeUnavailable,
    RecordsIntake,
    RecordsRequestReceipt,
    records_intake_available,
    records_requests_of,
    register_records_intake,
    registered_records_intakes,
    submit_records_request,
    unregister_records_intake,
)
from baselith.core.compliance.records_policy import (
    ConsumerCheck,
    EgressDestination,
    PolicyConsumer,
    PolicyResolution,
    PolicyStatus,
    RecordsPolicy,
    invalidate_records_policy,
    register_policy_consumer,
    register_records_policy_resolver,
    registered_policy_consumers,
    resolve_records_policy,
    unregister_policy_consumer,
    unregister_records_policy_resolver,
)
from baselith.core.compliance.registry import (
    AiSystemNotFoundError,
    AiSystemRegistry,
    AiSystemStore,
    InMemoryAiSystemStore,
    get_ai_system_registry,
    reset_ai_system_registry,
)
from baselith.core.compliance.types import (
    AiSystem,
    AnnexIIIArea,
    Art6Derogation,
    ConformityRecord,
    LifecycleStage,
    OperatorRole,
    RiskCategory,
)

#: Names this package exported before 1.7 and no longer does.
_REMOVED_IN_1_7: Final = frozenset(
    {
        "AnnexIVSection",
        "ComplianceReviewScheduler",
        "DataProtectionImpactAssessment",
        "DpiaRisk",
        "DpiaService",
        "DpiaTrigger",
        "FriaRisk",
        "FriaService",
        "FundamentalRightsImpactAssessment",
        "HarmCategory",
        "IdentifiedRisk",
        "InMemoryPostMarketStore",
        "InstructionsForUse",
        "InstructionsService",
        "InternationalTransfer",
        "LawfulBasis",
        "MonitoringMetric",
        "PostMarketMonitoringPlan",
        "PostMarketObservation",
        "PostMarketService",
        "PostMarketStore",
        "ProcessingActivity",
        "ProcessingRole",
        "RiskLikelihood",
        "RiskManagementService",
        "RiskManagementSystem",
        "RiskSeverity",
        "RiskTreatment",
        "RopaService",
        "TechnicalDocumentation",
        "TechnicalDocumentationService",
        "draft_from_system",
        "draft_instructions",
        "get_dpia_service",
        "get_fria_service",
        "get_instructions_service",
        "get_post_market_service",
        "get_risk_management_service",
        "get_ropa_service",
        "get_technical_documentation_service",
        "reset_artefact_services",
        "reset_document_services",
        "reset_post_market_service",
        "sweep_summary",
    }
)

# Hidden from type checkers: bound for them, the hook would turn every misspelt
# attribute into ``Any`` instead of an error, and a removed name would stop
# being flagged at its use. Submodules (``from baselith.core.compliance import
# persistence``) never reach the hook: the import system finds them itself.
if not TYPE_CHECKING:

    def __getattr__(name: str) -> object:
        """Say a removed name was removed, instead of reading as a typo."""
        if name in _REMOVED_IN_1_7:
            raise AttributeError(
                f"{name} was removed from baselith.core.compliance in 1.7; "
                "no replacement is shipped in this package"
            )
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    # Types
    "AiSystem",
    "AnnexIIIArea",
    "Art6Derogation",
    "ConformityRecord",
    "LifecycleStage",
    "OperatorRole",
    "RiskCategory",
    # Art. 5
    "ProhibitedPractice",
    "ProhibitedPracticeError",
    "ProhibitionScreening",
    "screen_practices",
    "enforce_practices",
    # Art. 6
    "ClassificationResult",
    "classify_system",
    "obligations_for",
    # Registry
    "AiSystemRegistry",
    "AiSystemStore",
    "InMemoryAiSystemStore",
    "AiSystemNotFoundError",
    "get_ai_system_registry",
    "reset_ai_system_registry",
    # Deployment posture
    "ComplianceProfile",
    "ComplianceProfileError",
    "ProfileReport",
    "Requirement",
    "evaluate_profile",
    "enforce_profile",
    # Posture-requirement seam
    "register_profile_requirements",
    "registered_profile_sources",
    "unregister_profile_requirements",
    # Evidence-collector seam
    "CollectorSpec",
    "EvidenceDraft",
    "EvidenceOutcome",
    "register_evidence_collector",
    "registered_collectors",
    # Records-request intake seam
    "IntakeUnavailable",
    "RecordsIntake",
    "RecordsRequestReceipt",
    "records_intake_available",
    "records_requests_of",
    "register_records_intake",
    "registered_records_intakes",
    "submit_records_request",
    "unregister_records_intake",
    # Records-policy seam
    "ConsumerCheck",
    "EgressDestination",
    "PolicyConsumer",
    "PolicyResolution",
    "PolicyStatus",
    "RecordsPolicy",
    "invalidate_records_policy",
    "register_policy_consumer",
    "register_records_policy_resolver",
    "registered_policy_consumers",
    "resolve_records_policy",
    "unregister_policy_consumer",
    "unregister_records_policy_resolver",
]
