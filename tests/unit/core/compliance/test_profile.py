"""Tests for the compliance profile gate."""

from __future__ import annotations

import pytest

from baselith.core.compliance.profile import (
    ComplianceProfile,
    ComplianceProfileError,
    enforce_profile,
    evaluate_profile,
)
from baselith.core.config.audit import reset_audit_config
from baselith.core.config.compliance import reset_compliance_config


@pytest.fixture(autouse=True)
def _clean_config():
    reset_audit_config()
    reset_compliance_config()
    yield
    reset_audit_config()
    reset_compliance_config()


class TestProfileResolution:
    def test_off_profile_imposes_nothing(self):
        report = evaluate_profile(ComplianceProfile.OFF)
        assert report.requirements == []
        assert report.satisfied is True

    def test_unknown_profile_falls_back_to_off(self):
        assert evaluate_profile("nonsense").profile is ComplianceProfile.OFF

    def test_profile_is_read_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("BASELITH_COMPLIANCE_PROFILE", "nis2")
        assert evaluate_profile().profile is ComplianceProfile.NIS2

    def test_string_profiles_are_accepted(self):
        assert (
            evaluate_profile("ai-act-high-risk").profile
            is ComplianceProfile.AI_ACT_HIGH_RISK
        )


class TestRequirements:
    def test_default_deployment_has_gaps_under_a_real_profile(self, monkeypatch):
        monkeypatch.delenv("AUDIT_ENABLED", raising=False)
        reset_audit_config()
        report = evaluate_profile(ComplianceProfile.AI_ACT_HIGH_RISK)
        assert report.satisfied is False
        assert "AUDIT_ENABLED" in [g.setting for g in report.gaps]

    def test_high_risk_requires_the_ai_act_incident_clock(self):
        settings = [
            r.setting
            for r in evaluate_profile(ComplianceProfile.AI_ACT_HIGH_RISK).requirements
        ]
        assert "AI_ACT_INCIDENT_REPORTING_ENABLED" in settings
        assert "COMPLIANCE_ENABLED" in settings

    def test_gdpr_profile_requires_the_breach_clock_not_the_nis2_one(self):
        settings = [
            r.setting for r in evaluate_profile(ComplianceProfile.GDPR).requirements
        ]
        assert "GDPR_BREACH_REPORTING_ENABLED" in settings
        assert "INCIDENT_REPORTING_ENABLED" not in settings

    def test_full_profile_covers_every_regime(self):
        settings = [
            r.setting for r in evaluate_profile(ComplianceProfile.FULL).requirements
        ]
        for setting in (
            "INCIDENT_REPORTING_ENABLED",
            "DORA_INCIDENT_REPORTING_ENABLED",
            "AI_ACT_INCIDENT_REPORTING_ENABLED",
            "GDPR_BREACH_REPORTING_ENABLED",
            "PRIVACY_ENABLED",
            "TRANSPARENCY_ENABLED",
        ):
            assert setting in settings

    def test_retention_below_the_floor_is_a_gap(self, monkeypatch):
        monkeypatch.setenv("AUDIT_ENABLED", "true")
        monkeypatch.setenv("AUDIT_DB_PATH", "/tmp/audit.db")
        monkeypatch.setenv("AUDIT_RETENTION_DAYS", "30")
        reset_audit_config()
        gaps = [g.setting for g in evaluate_profile(ComplianceProfile.NIS2).gaps]
        assert "AUDIT_RETENTION_DAYS" in gaps

    def test_keep_forever_retention_satisfies_the_floor(self, monkeypatch):
        monkeypatch.setenv("AUDIT_ENABLED", "true")
        monkeypatch.setenv("AUDIT_DB_PATH", "/tmp/audit.db")
        monkeypatch.setenv("AUDIT_RETENTION_DAYS", "0")
        reset_audit_config()
        gaps = [g.setting for g in evaluate_profile(ComplianceProfile.NIS2).gaps]
        assert "AUDIT_RETENTION_DAYS" not in gaps


class TestEnforcement:
    def test_gaps_only_warn_by_default(self, monkeypatch):
        monkeypatch.delenv("BASELITH_COMPLIANCE_PROFILE_STRICT", raising=False)
        report = enforce_profile(ComplianceProfile.AI_ACT_HIGH_RISK)
        assert report.satisfied is False

    def test_strict_mode_raises_on_a_gap(self, monkeypatch):
        monkeypatch.setenv("BASELITH_COMPLIANCE_PROFILE_STRICT", "true")
        with pytest.raises(ComplianceProfileError) as excinfo:
            enforce_profile(ComplianceProfile.AI_ACT_HIGH_RISK)
        assert "not satisfied" in str(excinfo.value)
        assert excinfo.value.report.gaps

    @pytest.mark.parametrize("name", ["ai_act_high_risk", "nonsense"])
    def test_strict_mode_refuses_a_name_it_does_not_know(self, monkeypatch, name):
        """Read as ``off``, a misspelled profile checked nothing at all."""
        from baselith.core.bootstrap.process import check_compliance_profile

        monkeypatch.setenv("BASELITH_COMPLIANCE_PROFILE", name)
        assert enforce_profile().profile is ComplianceProfile.OFF  # not strict

        monkeypatch.setenv("BASELITH_COMPLIANCE_PROFILE_STRICT", "true")
        with pytest.raises(ComplianceProfileError, match=name):
            check_compliance_profile()  # what both processes run at start-up

    def test_strict_mode_reads_an_empty_name_as_no_profile(self, monkeypatch):
        monkeypatch.setenv("BASELITH_COMPLIANCE_PROFILE", " ")
        monkeypatch.setenv("BASELITH_COMPLIANCE_PROFILE_STRICT", "true")
        assert enforce_profile().profile is ComplianceProfile.OFF

    @pytest.mark.parametrize("name", ["ai-act-high-risk", "nonsense"])
    def test_a_misspelled_strict_switch_stops_the_start(self, monkeypatch, name):
        """``ture`` was read as "not strict": the gaps were only logged."""
        from baselith.core.bootstrap.process import check_compliance_profile

        monkeypatch.setenv("BASELITH_COMPLIANCE_PROFILE", name)
        monkeypatch.setenv("BASELITH_COMPLIANCE_PROFILE_STRICT", "ture")
        with pytest.raises(ComplianceProfileError) as refused:
            check_compliance_profile()
        for part in ("BASELITH_COMPLIANCE_PROFILE_STRICT", "'ture'", "true", "off"):
            assert part in str(refused.value)

    @pytest.mark.parametrize("value", ["", "  ", "off", "No", "0"])
    def test_an_empty_or_false_strict_switch_only_warns(self, monkeypatch, value):
        monkeypatch.setenv("BASELITH_COMPLIANCE_PROFILE_STRICT", value)
        assert not enforce_profile(ComplianceProfile.AI_ACT_HIGH_RISK).satisfied

    @pytest.mark.parametrize("name", ["", "off"])
    def test_the_strict_switch_is_not_read_without_a_profile(self, monkeypatch, name):
        monkeypatch.setenv("BASELITH_COMPLIANCE_PROFILE", name)
        monkeypatch.setenv("BASELITH_COMPLIANCE_PROFILE_STRICT", "ture")
        assert enforce_profile().profile is ComplianceProfile.OFF

    def test_strict_mode_is_silent_when_off_profile(self, monkeypatch):
        monkeypatch.setenv("BASELITH_COMPLIANCE_PROFILE_STRICT", "true")
        assert enforce_profile(ComplianceProfile.OFF).satisfied is True

    def test_the_profile_never_flips_a_setting_on(self, monkeypatch):
        monkeypatch.delenv("AUDIT_ENABLED", raising=False)
        reset_audit_config()
        enforce_profile(ComplianceProfile.FULL)
        from baselith.core.config.audit import get_audit_config

        # Reporting a gap must not have enabled anything behind the operator.
        assert get_audit_config().enabled is False


class TestAuditChainKeyRequirement:
    """An unkeyed hash chain is not tamper-evident, so a profile reports it."""

    def _audit_on(self, monkeypatch, **extra) -> None:
        monkeypatch.setenv("AUDIT_ENABLED", "true")
        monkeypatch.setenv("AUDIT_DB_PATH", "/tmp/audit.db")
        for name, value in extra.items():
            monkeypatch.setenv(name, value)
        reset_audit_config()

    def test_an_unkeyed_chain_is_a_gap_when_auditing_is_on(self, monkeypatch):
        monkeypatch.delenv("AUDIT_CHAIN_HMAC_KEY", raising=False)
        self._audit_on(monkeypatch)
        report = evaluate_profile(ComplianceProfile.NIS2)
        assert "AUDIT_CHAIN_HMAC_KEY" in [g.setting for g in report.gaps]

    def test_a_keyed_chain_satisfies_it(self, monkeypatch):
        self._audit_on(monkeypatch, AUDIT_CHAIN_HMAC_KEY="k" * 32)
        report = evaluate_profile(ComplianceProfile.NIS2)
        assert "AUDIT_CHAIN_HMAC_KEY" not in [g.setting for g in report.gaps]

    def test_every_audit_profile_carries_it(self, monkeypatch):
        monkeypatch.delenv("AUDIT_CHAIN_HMAC_KEY", raising=False)
        self._audit_on(monkeypatch)
        for profile in (
            ComplianceProfile.GDPR,
            ComplianceProfile.NIS2,
            ComplianceProfile.DORA,
            ComplianceProfile.AI_ACT_LIMITED_RISK,
            ComplianceProfile.AI_ACT_HIGH_RISK,
            ComplianceProfile.FULL,
        ):
            settings = [r.setting for r in evaluate_profile(profile).requirements]
            assert "AUDIT_CHAIN_HMAC_KEY" in settings, profile

    def test_the_report_never_carries_the_key(self, monkeypatch):
        self._audit_on(monkeypatch, AUDIT_CHAIN_HMAC_KEY="s3cret-chain-key-value")
        rendered = str(evaluate_profile(ComplianceProfile.FULL).to_dict())
        assert "s3cret-chain-key-value" not in rendered

    def test_it_is_not_asked_when_auditing_is_off(self, monkeypatch):
        monkeypatch.delenv("AUDIT_ENABLED", raising=False)
        reset_audit_config()
        settings = [
            r.setting for r in evaluate_profile(ComplianceProfile.NIS2).requirements
        ]
        assert "AUDIT_CHAIN_HMAC_KEY" not in settings
        assert "AUDIT_ENABLED" in settings  # the gap that already says it

    def test_a_disabled_chain_cannot_satisfy_it(self, monkeypatch):
        self._audit_on(
            monkeypatch, AUDIT_HASH_CHAIN="false", AUDIT_CHAIN_HMAC_KEY="k" * 32
        )
        gap = next(
            g
            for g in evaluate_profile(ComplianceProfile.NIS2).gaps
            if g.setting == "AUDIT_CHAIN_HMAC_KEY"
        )
        assert gap.actual == "chain off"
