"""AI-governance configuration (EU AI Act inventory and posture).

Gates the AI system registry and the compliance routes. Opt-in and default-off:
with ``COMPLIANCE_ENABLED`` unset nothing is registered and no storage is
touched.

The registry store defaults to in-memory. That is the right default for a
framework (tests, single-process development) and the wrong one for production,
where the inventory must outlive the process by years — set the DB path.

The settings of the governance artefacts that were removed in 1.7 (their store
paths and the review-sweep switch) bind nothing here; a deployment that still
sets them boots as before. Whatever provides those artefacts reads its own, and
adds them to a regulatory posture through
:func:`~baselith.core.compliance.profile_sources.register_profile_requirements`.
"""

from __future__ import annotations

import logging

from pydantic import Field
from pydantic_settings import SettingsConfigDict

from baselith.core.config._aliased import AliasedSettings
from baselith.core.config.overrides import overridable

logger = logging.getLogger(__name__)


class ComplianceConfig(AliasedSettings):
    """Configuration for the AI-governance subsystem."""

    model_config = SettingsConfigDict(case_sensitive=False, extra="ignore")

    enabled: bool = Field(default=False, alias="COMPLIANCE_ENABLED")

    #: Refuse to register a system that declares an Art. 5 prohibited practice,
    #: instead of recording it as PROHIBITED and continuing. Off by default so
    #: an operator can inventory a system *before* deciding to retire it.
    block_prohibited_practices: bool = Field(
        default=False, alias="COMPLIANCE_BLOCK_PROHIBITED_PRACTICES"
    )

    #: Durable store of the AI system registry. Unset keeps the non-durable
    #: in-memory reference store, so behaviour is unchanged unless a path is
    #: provided.
    registry_db_path: str | None = Field(
        default=None, alias="COMPLIANCE_REGISTRY_DB_PATH"
    )


_compliance_config: ComplianceConfig | None = None


@overridable(ComplianceConfig)
def get_compliance_config() -> ComplianceConfig:
    """Get or create the global compliance configuration instance."""
    global _compliance_config
    if _compliance_config is None:
        _compliance_config = ComplianceConfig()
    return _compliance_config


def reset_compliance_config() -> None:
    """Drop the cached configuration (tests re-read the environment)."""
    global _compliance_config
    _compliance_config = None


__all__ = [
    "ComplianceConfig",
    "get_compliance_config",
    "reset_compliance_config",
]
