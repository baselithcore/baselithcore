"""The posture check asks for what this package provides, and for nothing else.

The governance artefacts left the package in 1.7, so a profile may not demand
the stores and the sweep that belonged to them: a deployment would have to set
variables nothing reads, and the report would call a posture satisfied that the
package cannot back. Whatever provides those artefacts contributes its own
requirements through :func:`register_profile_requirements`.
"""

from __future__ import annotations

import pytest

from baselith.core.compliance import (
    ComplianceProfile,
    ComplianceProfileError,
    Requirement,
    enforce_profile,
    evaluate_profile,
    register_profile_requirements,
    registered_profile_sources,
    unregister_profile_requirements,
)
from baselith.core.config import incidents, privacy, transparency
from baselith.core.config.audit import reset_audit_config
from baselith.core.config.compliance import reset_compliance_config

#: Settings of artefacts that no module of this package provides any more.
REMOVED_ARTEFACT_SETTINGS = (
    "COMPLIANCE_DOCUMENTS_DB_PATH",
    "COMPLIANCE_RISK_DB_PATH",
    "COMPLIANCE_INSTRUCTIONS_DB_PATH",
    "COMPLIANCE_POST_MARKET_DB_PATH",
    "COMPLIANCE_POST_MARKET_SWEEP_ENABLED",
    "COMPLIANCE_DPIA_DB_PATH",
)

PROFILES_THAT_ONCE_ASKED = (
    ComplianceProfile.GDPR,
    ComplianceProfile.AI_ACT_HIGH_RISK,
    ComplianceProfile.FULL,
)


def _reset_configs() -> None:
    """Drop every cached configuration the profiles read."""
    reset_audit_config()
    reset_compliance_config()
    incidents._incident_config = None
    privacy._privacy_config = None
    transparency._transparency_config = None


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("BASELITH_COMPLIANCE_PROFILE_STRICT", raising=False)
    _reset_configs()
    # Every test here starts from the package alone. A source left registered by
    # whatever ran earlier in the process (a plugin initialised and never shut
    # down) would otherwise be read as a requirement of this package.
    inherited = registered_profile_sources()
    for name in inherited:
        unregister_profile_requirements(name)
    yield
    for name in registered_profile_sources():
        unregister_profile_requirements(name)
    for name, source in inherited.items():
        register_profile_requirements(name, source)
    _reset_configs()


def _settings(profile: ComplianceProfile) -> list[str]:
    return [r.setting for r in evaluate_profile(profile).requirements]


class TestCoreAsksForWhatItProvides:
    @pytest.mark.parametrize("profile", PROFILES_THAT_ONCE_ASKED)
    def test_no_profile_names_a_setting_of_a_removed_artefact(
        self, profile: ComplianceProfile
    ) -> None:
        settings = _settings(profile)

        for removed in REMOVED_ARTEFACT_SETTINGS:
            assert removed not in settings, removed

    def test_the_inventory_store_is_still_required_for_the_high_risk_posture(
        self,
    ) -> None:
        settings = _settings(ComplianceProfile.AI_ACT_HIGH_RISK)

        assert "COMPLIANCE_ENABLED" in settings
        assert "COMPLIANCE_REGISTRY_DB_PATH" in settings

    def test_gdpr_still_asks_for_the_privacy_settings_core_serves(self) -> None:
        settings = _settings(ComplianceProfile.GDPR)

        assert "PRIVACY_CONSENT_DB_PATH" in settings
        assert "GDPR_BREACH_REPORTING_ENABLED" in settings

    @pytest.mark.parametrize(
        "profile",
        (ComplianceProfile.AI_ACT_HIGH_RISK, ComplianceProfile.FULL),
    )
    def test_a_strict_deployment_can_satisfy_the_profile_with_core_alone(
        self,
        profile: ComplianceProfile,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path,
    ) -> None:
        """No variable that nothing reads has to be invented to start."""
        env = {
            "AUDIT_ENABLED": "true",
            "AUDIT_DB_PATH": str(tmp_path / "audit.db"),
            "AUDIT_RETENTION_DAYS": "0",
            "AUDIT_CHAIN_HMAC_KEY": "k" * 32,
            "TRANSPARENCY_ENABLED": "true",
            "COMPLIANCE_ENABLED": "true",
            "COMPLIANCE_REGISTRY_DB_PATH": str(tmp_path / "registry.db"),
            "AI_ACT_INCIDENT_REPORTING_ENABLED": "true",
            "PRIVACY_ENABLED": "true",
            "PRIVACY_CONSENT_DB_PATH": str(tmp_path / "consent.db"),
            "PRIVACY_AUTOMATED_DECISIONS_DB_PATH": str(tmp_path / "decisions.db"),
            "PRIVACY_RETENTION_DAYS": "30",
            "INCIDENT_REPORTING_ENABLED": "true",
            "DORA_INCIDENT_REPORTING_ENABLED": "true",
            "GDPR_BREACH_REPORTING_ENABLED": "true",
        }
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("BASELITH_COMPLIANCE_PROFILE_STRICT", "true")
        _reset_configs()

        report = enforce_profile(profile)

        assert report.satisfied, [g.setting for g in report.gaps]


class TestRequirementSources:
    def test_a_registered_source_adds_its_requirements(self) -> None:
        register_profile_requirements(
            "artefacts",
            lambda profile: [
                Requirement(
                    setting="ARTEFACT_STORE_PATH",
                    why="held for ten years",
                    expected="a filesystem path",
                    satisfied=False,
                )
            ],
        )

        report = evaluate_profile(ComplianceProfile.AI_ACT_HIGH_RISK)

        assert "ARTEFACT_STORE_PATH" in [g.setting for g in report.gaps]

    def test_the_source_is_asked_about_the_profile_being_evaluated(self) -> None:
        asked: list[ComplianceProfile] = []

        def source(profile: ComplianceProfile) -> list[Requirement]:
            asked.append(profile)
            return []

        register_profile_requirements("recorder", source)

        evaluate_profile(ComplianceProfile.GDPR)
        evaluate_profile(ComplianceProfile.NIS2)

        assert asked == [ComplianceProfile.GDPR, ComplianceProfile.NIS2]

    def test_a_source_decides_for_which_profiles_it_speaks(self) -> None:
        register_profile_requirements(
            "dpia-only",
            lambda profile: (
                [Requirement(setting="DPIA_STORE", why="Art. 35", satisfied=True)]
                if profile in (ComplianceProfile.GDPR, ComplianceProfile.FULL)
                else []
            ),
        )

        assert "DPIA_STORE" in _settings(ComplianceProfile.GDPR)
        assert "DPIA_STORE" not in _settings(ComplianceProfile.NIS2)

    def test_the_off_profile_asks_nobody(self) -> None:
        asked: list[ComplianceProfile] = []
        register_profile_requirements(
            "recorder", lambda profile: asked.append(profile) or []
        )

        report = evaluate_profile(ComplianceProfile.OFF)

        assert report.requirements == []
        assert asked == []

    def test_registering_a_name_again_replaces_the_source(self) -> None:
        register_profile_requirements(
            "artefacts", lambda p: [Requirement(setting="OLD", why="x", satisfied=True)]
        )
        register_profile_requirements(
            "artefacts", lambda p: [Requirement(setting="NEW", why="x", satisfied=True)]
        )

        settings = _settings(ComplianceProfile.GDPR)

        assert "NEW" in settings
        assert "OLD" not in settings

    def test_an_unregistered_source_is_not_asked_again(self) -> None:
        register_profile_requirements(
            "artefacts", lambda p: [Requirement(setting="GONE", why="x")]
        )
        unregister_profile_requirements("artefacts")
        unregister_profile_requirements("artefacts")  # idempotent

        assert "GONE" not in _settings(ComplianceProfile.GDPR)
        assert "artefacts" not in registered_profile_sources()

    def test_a_satisfied_source_leaves_the_profile_satisfiable(self) -> None:
        register_profile_requirements(
            "fine", lambda p: [Requirement(setting="OK", why="x", satisfied=True)]
        )

        report = evaluate_profile(ComplianceProfile.NIS2)

        assert "OK" not in [g.setting for g in report.gaps]


class TestASourceThatCannotAnswer:
    """A posture nobody could evaluate must never read as a posture met."""

    @staticmethod
    def _broken(profile: ComplianceProfile) -> list[Requirement]:
        raise RuntimeError("store unreachable: /secret/path")

    def test_it_becomes_a_gap_naming_the_source(self) -> None:
        register_profile_requirements("artefacts", self._broken)

        report = evaluate_profile(ComplianceProfile.AI_ACT_HIGH_RISK)

        gap = next(g for g in report.gaps if "artefacts" in g.setting)
        assert gap.satisfied is False

    def test_the_gap_carries_the_kind_of_failure_and_not_its_message(self) -> None:
        register_profile_requirements("artefacts", self._broken)

        report = evaluate_profile(ComplianceProfile.AI_ACT_HIGH_RISK)

        text = " ".join(
            f"{g.setting} {g.why} {g.actual}"
            for g in report.gaps
            if "artefacts" in g.setting
        )
        assert "RuntimeError" in text
        assert "/secret/path" not in text

    def test_strict_mode_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BASELITH_COMPLIANCE_PROFILE_STRICT", "true")
        register_profile_requirements("artefacts", self._broken)

        with pytest.raises(ComplianceProfileError):
            enforce_profile(ComplianceProfile.NIS2)

    def test_the_other_sources_are_still_asked(self) -> None:
        register_profile_requirements("artefacts", self._broken)
        register_profile_requirements(
            "healthy",
            lambda p: [Requirement(setting="HEALTHY", why="x", satisfied=True)],
        )

        assert "HEALTHY" in _settings(ComplianceProfile.NIS2)
