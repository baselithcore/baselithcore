"""Compliance profiles — one switch that checks the whole posture.

The regulatory subsystems are individually opt-in, which is correct for a
framework: nobody should inherit NIS2 reporting because they installed a chat
library. The cost is that a deployment which *is* in scope has to get roughly a
dozen independent flags right, and a single one left off is invisible until an
auditor finds it.

A profile inverts that. It names a regulatory posture and states which settings
that posture requires; :func:`evaluate_profile` reports what is missing. The
requirements are those of what this package provides; whatever provides further
obligations adds its own through
:func:`~baselith.core.compliance.profile_sources.register_profile_requirements`.

**It deliberately does not turn anything on.** Silently enabling durable audit
storage, retention sweeps or incident clocks because an env var named a profile
would change behaviour the operator never configured — including where data is
written and what gets deleted. The profile reports; the operator decides. In
strict mode a gap fails startup instead of warning.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from baselith.core.compliance.profile_sources import registered_profile_sources
from baselith.core.observability.logging import get_logger
from baselith.core.utils.env_flags import FALSE_VALUES, TRUE_VALUES, env_bool

logger = get_logger(__name__)


class ComplianceProfile(str, Enum):
    """Named regulatory postures."""

    OFF = "off"
    GDPR = "gdpr"
    NIS2 = "nis2"
    DORA = "dora"
    AI_ACT_LIMITED_RISK = "ai-act-limited-risk"
    AI_ACT_HIGH_RISK = "ai-act-high-risk"
    FULL = "full"


@dataclass
class Requirement:
    """One setting a profile requires, and why."""

    setting: str
    why: str
    satisfied: bool = False
    actual: Any = None
    expected: str = "enabled"

    def to_dict(self) -> dict[str, Any]:
        return {
            "setting": self.setting,
            "why": self.why,
            "expected": self.expected,
            "actual": self.actual,
            "satisfied": self.satisfied,
        }


@dataclass
class ProfileReport:
    """The result of checking a deployment against a profile."""

    profile: ComplianceProfile
    requirements: list[Requirement] = field(default_factory=list)

    @property
    def gaps(self) -> list[Requirement]:
        """Requirements the deployment does not currently satisfy."""
        return [r for r in self.requirements if not r.satisfied]

    @property
    def satisfied(self) -> bool:
        """Whether every requirement of the profile is met."""
        return not self.gaps

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile.value,
            "satisfied": self.satisfied,
            "requirements": [r.to_dict() for r in self.requirements],
            "gaps": [r.setting for r in self.gaps],
        }


def _audit_requirements() -> list[Requirement]:
    from baselith.core.config.audit import MIN_RETENTION_DAYS, get_audit_config

    config = get_audit_config()
    requirements = [
        Requirement(
            setting="AUDIT_ENABLED",
            why="AI Act Art. 12 / GDPR Art. 5(2): events must be recorded, "
            "not merely logged.",
            satisfied=config.enabled,
            actual=config.enabled,
        ),
        Requirement(
            setting="AUDIT_DB_PATH",
            why="Records must survive a restart to be evidence.",
            expected="a filesystem path",
            satisfied=bool(config.db_path),
            actual=config.db_path,
        ),
        Requirement(
            setting="AUDIT_RETENTION_DAYS",
            why=f"AI Act Art. 19 / Art. 26(6): keep the logs for at least "
            f"{MIN_RETENTION_DAYS} days.",
            expected=f">= {MIN_RETENTION_DAYS}",
            satisfied=config.retention_days == 0
            or config.retention_days >= MIN_RETENTION_DAYS,
            actual=config.retention_days,
        ),
    ]
    if config.enabled:
        # An unkeyed chain is reproducible by anyone who can write the file, so
        # it is not evidence against exactly the party who might edit it. The
        # key itself is never reported, only whether one is in force.
        keyed = config.hash_chain and config.chain_hmac_key is not None
        requirements.append(
            Requirement(
                setting="AUDIT_CHAIN_HMAC_KEY",
                why="AI Act Art. 12 / GDPR Art. 5(2): an unkeyed hash chain and its "
                "truncation checkpoint can be recomputed by whoever can write the "
                "file, so the trail is not tamper-evident against them.",
                expected="set (with AUDIT_HASH_CHAIN on)",
                satisfied=keyed,
                actual="set"
                if keyed
                else "not set"
                if config.hash_chain
                else "chain off",
            )
        )
    return requirements


def _privacy_requirements() -> list[Requirement]:
    from baselith.core.config.privacy import get_privacy_config

    config = get_privacy_config()
    return [
        Requirement(
            setting="PRIVACY_CONSENT_DB_PATH",
            why="GDPR Art. 7(1): consent must be demonstrable later, so the "
            "record chain has to outlive the process.",
            expected="a filesystem path",
            satisfied=bool(config.consent_db_path),
            actual=config.consent_db_path,
        ),
        Requirement(
            setting="PRIVACY_AUTOMATED_DECISIONS_DB_PATH",
            why="GDPR Art. 22(3): the register is the evidence that the "
            "safeguards exist and where subjects reach them.",
            expected="a filesystem path",
            satisfied=bool(config.automated_decisions_db_path),
            actual=config.automated_decisions_db_path,
        ),
        Requirement(
            setting="PRIVACY_ENABLED",
            why="GDPR Chapter III: data-subject rights must be servable.",
            satisfied=config.enabled,
            actual=config.enabled,
        ),
        Requirement(
            setting="PRIVACY_RETENTION_DAYS",
            why="GDPR Art. 5(1)(e): storage limitation must be enforced, "
            "not merely available.",
            expected="> 0",
            satisfied=config.retention_days > 0,
            actual=config.retention_days,
        ),
    ]


def _incident_requirements(*fields: tuple[str, str, str]) -> list[Requirement]:
    from baselith.core.config.incidents import get_incident_config

    config = get_incident_config()
    return [
        Requirement(
            setting=setting,
            why=why,
            satisfied=bool(getattr(config, attribute)),
            actual=getattr(config, attribute),
        )
        for attribute, setting, why in fields
    ]


def _transparency_requirements() -> list[Requirement]:
    from baselith.core.config.transparency import get_transparency_config

    config = get_transparency_config()
    return [
        Requirement(
            setting="TRANSPARENCY_ENABLED",
            why="AI Act Art. 50: disclose AI interaction and mark synthetic content.",
            satisfied=config.enabled,
            actual=config.enabled,
        )
    ]


def _governance_requirements() -> list[Requirement]:
    """The inventory: obligations attach to registered systems, so it must be kept."""
    from baselith.core.config.compliance import get_compliance_config

    config = get_compliance_config()
    return [
        Requirement(
            setting="COMPLIANCE_ENABLED",
            why="AI Act Art. 6/11/49: obligations attach to registered systems; "
            "an unlisted system cannot be shown compliant.",
            satisfied=config.enabled,
            actual=config.enabled,
        ),
        Requirement(
            setting="COMPLIANCE_REGISTRY_DB_PATH",
            why="Art. 49 — the AI system inventory must outlive the process.",
            expected="a filesystem path",
            satisfied=bool(config.registry_db_path),
            actual=config.registry_db_path,
        ),
    ]


_GDPR_INCIDENTS = (
    (
        "gdpr_enabled",
        "GDPR_BREACH_REPORTING_ENABLED",
        "GDPR Art. 33/34: the 72h clock.",
    ),
)
_NIS2_INCIDENTS = (
    ("enabled", "INCIDENT_REPORTING_ENABLED", "NIS2 Art. 23: the 24h/72h clock."),
)
_DORA_INCIDENTS = (
    ("dora_enabled", "DORA_INCIDENT_REPORTING_ENABLED", "DORA Art. 19: the 4h clock."),
)
_AI_ACT_INCIDENTS = (
    (
        "ai_act_enabled",
        "AI_ACT_INCIDENT_REPORTING_ENABLED",
        "AI Act Art. 73: the 2/10/15-day serious-incident clock.",
    ),
)


def _contributed_requirements(profile: ComplianceProfile) -> list[Requirement]:
    """Ask every registered source what it adds for ``profile``.

    A source that raises is reported as a gap rather than skipped: a posture that
    could not be evaluated must not read as one that was met. Only the kind of
    failure is shown, never its message, which may carry paths or credentials.
    """
    contributed: list[Requirement] = []
    for name, source in registered_profile_sources().items():
        try:
            contributed.extend(source(profile))
        except Exception as exc:
            kind = type(exc).__name__
            logger.warning(
                "compliance_profile_source_failed",
                extra={"source": name, "profile": profile.value, "error": kind},
            )
            contributed.append(
                Requirement(
                    setting=f"profile requirements of '{name}'",
                    why=f"The source could not be evaluated ({kind}); its part of "
                    "the posture is unknown.",
                    expected="evaluable",
                    satisfied=False,
                    actual=kind,
                )
            )
    return contributed


def requirements_for(profile: ComplianceProfile) -> list[Requirement]:
    """Return the requirements a profile imposes, evaluated against config.

    The requirements of this package come first, then those of every registered
    source, in registration order.
    """
    if profile is ComplianceProfile.OFF:
        return []
    return [*_core_requirements(profile), *_contributed_requirements(profile)]


def _core_requirements(profile: ComplianceProfile) -> list[Requirement]:
    """The requirements of what this package provides."""
    if profile is ComplianceProfile.GDPR:
        return [
            *_audit_requirements(),
            *_privacy_requirements(),
            *_incident_requirements(*_GDPR_INCIDENTS),
        ]
    if profile is ComplianceProfile.NIS2:
        return [*_audit_requirements(), *_incident_requirements(*_NIS2_INCIDENTS)]
    if profile is ComplianceProfile.DORA:
        return [
            *_audit_requirements(),
            *_incident_requirements(*_NIS2_INCIDENTS, *_DORA_INCIDENTS),
        ]
    if profile is ComplianceProfile.AI_ACT_LIMITED_RISK:
        return [*_audit_requirements(), *_transparency_requirements()]
    if profile is ComplianceProfile.AI_ACT_HIGH_RISK:
        return [
            *_audit_requirements(),
            *_transparency_requirements(),
            *_governance_requirements(),
            *_incident_requirements(*_AI_ACT_INCIDENTS),
        ]
    # FULL
    return [
        *_audit_requirements(),
        *_privacy_requirements(),
        *_transparency_requirements(),
        *_governance_requirements(),
        *_incident_requirements(
            *_NIS2_INCIDENTS, *_DORA_INCIDENTS, *_AI_ACT_INCIDENTS, *_GDPR_INCIDENTS
        ),
    ]


def evaluate_profile(profile: ComplianceProfile | str | None = None) -> ProfileReport:
    """Check the running configuration against a profile.

    ``profile`` defaults to ``BASELITH_COMPLIANCE_PROFILE``. An unknown name
    falls back to :attr:`ComplianceProfile.OFF` with a warning: it must not
    silently read as "compliant". :func:`enforce_profile` refuses it in strict
    mode.
    """
    raw = _requested_profile(profile)
    try:
        resolved = ComplianceProfile(raw)
    except ValueError:
        logger.warning(
            "unknown_compliance_profile",
            extra={"value": raw, "known": [p.value for p in ComplianceProfile]},
        )
        resolved = ComplianceProfile.OFF
    return ProfileReport(profile=resolved, requirements=requirements_for(resolved))


def _requested_profile(profile: ComplianceProfile | str | None) -> str:
    """The name asked for, normalised; an unset or empty one means ``off``."""
    import os

    if isinstance(profile, ComplianceProfile):
        return profile.value
    raw = os.getenv("BASELITH_COMPLIANCE_PROFILE", "") if profile is None else profile
    return str(raw).strip().lower() or ComplianceProfile.OFF.value


_STRICT_ENV_VAR = "BASELITH_COMPLIANCE_PROFILE_STRICT"


class ComplianceProfileError(RuntimeError):
    """Raised in strict mode when the deployment does not satisfy its profile."""

    def __init__(self, report: ProfileReport) -> None:
        gaps = "; ".join(f"{r.setting} (expected {r.expected})" for r in report.gaps)
        super().__init__(
            f"Compliance profile '{report.profile.value}' is not satisfied: {gaps}"
        )
        self.report = report


class UnknownComplianceProfileError(ComplianceProfileError):
    """Raised in strict mode when the configured name is no known profile.

    A :class:`ComplianceProfileError`, so what stops a start on a gap stops it
    on this too: strict mode with a misspelled profile used to check nothing.
    """

    def __init__(self, name: str) -> None:
        known = ", ".join(p.value for p in ComplianceProfile)
        RuntimeError.__init__(
            self, f"Unknown compliance profile {name!r}; expected one of: {known}"
        )
        self.report = ProfileReport(profile=ComplianceProfile.OFF)


class ComplianceStrictModeError(ComplianceProfileError):
    """Raised when a profile is set and its strict switch holds an unknown word.

    Whoever mistyped ``true`` asked for a start that refuses, and reading it as
    "not strict" gave them one that only warns.
    """

    def __init__(self, value: str) -> None:
        accepted = ", ".join(sorted(TRUE_VALUES | FALSE_VALUES))
        RuntimeError.__init__(
            self, f"{_STRICT_ENV_VAR}={value[:40]!r} is not one of: {accepted}"
        )
        self.report = ProfileReport(profile=ComplianceProfile.OFF)


def _strict_mode() -> bool:
    import os

    value = os.getenv(_STRICT_ENV_VAR, "").strip().lower()
    if value and value not in TRUE_VALUES | FALSE_VALUES:
        raise ComplianceStrictModeError(value)
    return env_bool(_STRICT_ENV_VAR, False)


def enforce_profile(profile: ComplianceProfile | str | None = None) -> ProfileReport:
    """Evaluate the profile and log — or raise, in strict mode — on any gap.

    Strict mode is ``BASELITH_COMPLIANCE_PROFILE_STRICT=true``. Use it in
    regulated deployments where starting up mis-configured is worse than not
    starting at all.

    Raises:
        ComplianceStrictModeError: A profile is set, and the value that should
            say whether it is strict is not a boolean.
        UnknownComplianceProfileError: Strict mode, and the name is unknown.
        ComplianceProfileError: Strict mode, and the configuration has a gap.
    """
    requested = _requested_profile(profile)
    strict = requested != ComplianceProfile.OFF.value and _strict_mode()
    if strict and requested not in {p.value for p in ComplianceProfile}:
        raise UnknownComplianceProfileError(requested)
    report = evaluate_profile(profile)
    if report.profile is ComplianceProfile.OFF or report.satisfied:
        if report.profile is not ComplianceProfile.OFF:
            logger.info(
                "compliance_profile_satisfied",
                extra={"profile": report.profile.value},
            )
        return report

    logger.warning(
        "compliance_profile_gaps",
        extra={
            "profile": report.profile.value,
            "gaps": [r.setting for r in report.gaps],
        },
    )
    for gap in report.gaps:
        logger.warning(
            "compliance_profile_gap | %s (expected %s, got %s) — %s",
            gap.setting,
            gap.expected,
            gap.actual,
            gap.why,
        )
    if strict:
        raise ComplianceProfileError(report)
    return report


__all__ = [
    "ComplianceProfile",
    "ComplianceProfileError",
    "ProfileReport",
    "Requirement",
    "UnknownComplianceProfileError",
    "enforce_profile",
    "evaluate_profile",
    "requirements_for",
]
