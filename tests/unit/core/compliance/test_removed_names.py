"""The governance artefacts are gone from ``baselith.core.compliance``.

What stays is the inventory: the types, the Art. 5 screening, the Art. 6
classification, the registry, the posture check, the evidence-collector seam and
the public SQLite store base. A name that used to live here fails with an error
that says it was removed, instead of an anonymous ``AttributeError`` that reads
like a typo.
"""

from __future__ import annotations

import importlib
import pkgutil
import re

import pytest

import baselith.core.compliance as compliance
from baselith.core.compliance import persistence

#: What the package exports: nothing else is public.
STAYING = frozenset(
    {
        "AiSystem",
        "AiSystemNotFoundError",
        "AiSystemRegistry",
        "AiSystemStore",
        "AnnexIIIArea",
        "Art6Derogation",
        "ClassificationResult",
        "CollectorSpec",
        "ComplianceProfile",
        "ComplianceProfileError",
        "ConformityRecord",
        "ConsumerCheck",
        "EgressDestination",
        "EvidenceDraft",
        "EvidenceOutcome",
        "InMemoryAiSystemStore",
        "IntakeUnavailable",
        "LifecycleStage",
        "OperatorRole",
        "PolicyConsumer",
        "PolicyResolution",
        "PolicyStatus",
        "ProfileReport",
        "ProhibitedPractice",
        "ProhibitedPracticeError",
        "ProhibitionScreening",
        "RecordsIntake",
        "RecordsPolicy",
        "RecordsRequestReceipt",
        "Requirement",
        "RiskCategory",
        "classify_system",
        "enforce_practices",
        "enforce_profile",
        "evaluate_profile",
        "get_ai_system_registry",
        "invalidate_records_policy",
        "obligations_for",
        "records_intake_available",
        "records_requests_of",
        "register_evidence_collector",
        "register_policy_consumer",
        "register_profile_requirements",
        "register_records_intake",
        "register_records_policy_resolver",
        "registered_collectors",
        "registered_policy_consumers",
        "registered_profile_sources",
        "registered_records_intakes",
        "reset_ai_system_registry",
        "resolve_records_policy",
        "screen_practices",
        "submit_records_request",
        "unregister_policy_consumer",
        "unregister_profile_requirements",
        "unregister_records_intake",
        "unregister_records_policy_resolver",
    }
)

#: The names the package exported before 1.7 and no longer does.
REMOVED = (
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
)

#: Modules removed from the package, and the package that held the SOC 2 engine.
REMOVED_MODULES = (
    "annex_iv",
    "artefact_services",
    "documents",
    "dpia",
    "fria",
    "instructions",
    "post_market",
    "post_market_service",
    "review_sweep",
    "risk_management",
    "ropa",
    "soc2",
    "soc2.service",
    "_moved",
)

#: The package layout after the removal.
FINAL_LAYOUT = frozenset(
    {
        "classification",
        "egress",
        "evidence",
        "persistence",
        "profile",
        "profile_sources",
        "prohibited",
        "records_intake",
        "records_policy",
        "registry",
        "types",
    }
)


def test_the_removed_list_is_forty_four_names_and_disjoint_from_the_staying_ones() -> (
    None
):
    assert len(REMOVED) == len(set(REMOVED)) == 44
    assert not set(REMOVED) & STAYING


@pytest.mark.parametrize("name", REMOVED)
def test_removed_name_error_says_removed_in_1_7(name: str) -> None:
    with pytest.raises(
        AttributeError, match=r"removed from baselith\.core\.compliance in 1\.7"
    ) as caught:
        getattr(compliance, name)

    message = str(caught.value)
    assert name in message
    assert "baselith.core.compliance" in message
    assert "no replacement is shipped in this package" in message
    assert not hasattr(compliance, name)


def test_the_removed_name_error_does_not_name_a_destination() -> None:
    with pytest.raises(AttributeError) as caught:
        compliance.FriaService  # type: ignore[attr-defined]

    assert re.fullmatch(
        r"FriaService was removed from baselith\.core\.compliance in 1\.7; "
        r"no replacement is shipped in this package",
        str(caught.value),
    )


def test_an_unknown_name_is_a_plain_attribute_error() -> None:
    with pytest.raises(AttributeError) as caught:
        compliance.not_a_thing  # type: ignore[attr-defined]

    assert "removed" not in str(caught.value)
    assert "not_a_thing" in str(caught.value)
    assert not hasattr(compliance, "not_a_thing")


@pytest.mark.parametrize("module", REMOVED_MODULES)
def test_a_removed_module_is_an_ordinary_module_not_found(module: str) -> None:
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(f"baselith.core.compliance.{module}")


def test_a_kept_submodule_still_imports_from_the_package() -> None:
    from baselith.core.compliance import persistence as imported

    assert imported is persistence


@pytest.mark.parametrize("module", sorted(FINAL_LAYOUT))
def test_every_kept_module_imports(module: str) -> None:
    assert importlib.import_module(f"baselith.core.compliance.{module}")


def test_core_compliance_has_no_governance_modules() -> None:
    found = {info.name for info in pkgutil.iter_modules(compliance.__path__)}

    assert found == FINAL_LAYOUT


def test_all_is_exactly_the_staying_names() -> None:
    assert len(compliance.__all__) == len(set(compliance.__all__)) == 57
    assert set(compliance.__all__) == STAYING
    for name in compliance.__all__:
        assert getattr(compliance, name) is not None


def test_the_store_module_keeps_the_public_base_and_the_inventory_store() -> None:
    assert sorted(persistence.__all__) == [
        "RecordExistsError",
        "SQLiteAiSystemStore",
        "SQLiteJsonStore",
    ]
    for gone in (
        "SQLiteDpiaStore",
        "SQLiteFriaStore",
        "SQLiteInstructionsStore",
        "SQLitePostMarketStore",
        "SQLiteRiskManagementStore",
        "SQLiteRopaStore",
        "SQLiteTechnicalDocumentationStore",
    ):
        assert not hasattr(persistence, gone), gone
