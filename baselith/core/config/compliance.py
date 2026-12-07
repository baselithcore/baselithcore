"""AI-governance configuration (EU AI Act inventory and posture).

Gates the AI system registry and the compliance routes. Opt-in and default-off:
with ``COMPLIANCE_ENABLED`` unset nothing is registered and no storage is
touched.

The registry store defaults to in-memory. That is the right default for a
framework (tests, single-process development) and the wrong one for production,
where the inventory must outlive the process by years — set the DB path.

Six more settings (five store paths and the sweep switch) are read only by the
compliance profile check (:mod:`baselith.core.compliance.profile`), which reports
whether a deployment declaring a regulatory posture has configured them. Nothing
in this package stores or schedules anything on their account.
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

    #: Reported by the compliance profile check as a durable-store requirement of
    #: the ``ai-act-high-risk`` and ``full`` postures; no module of this package
    #: reads it to open a store.
    documents_db_path: str | None = Field(
        default=None, alias="COMPLIANCE_DOCUMENTS_DB_PATH"
    )
    #: Reported by the compliance profile check, like ``COMPLIANCE_DOCUMENTS_DB_PATH``.
    risk_db_path: str | None = Field(default=None, alias="COMPLIANCE_RISK_DB_PATH")
    #: Reported by the compliance profile check, like ``COMPLIANCE_DOCUMENTS_DB_PATH``.
    instructions_db_path: str | None = Field(
        default=None, alias="COMPLIANCE_INSTRUCTIONS_DB_PATH"
    )
    #: Reported by the compliance profile check, like ``COMPLIANCE_DOCUMENTS_DB_PATH``.
    post_market_db_path: str | None = Field(
        default=None, alias="COMPLIANCE_POST_MARKET_DB_PATH"
    )
    #: Reported by the compliance profile check as a requirement of the ``gdpr``
    #: and ``full`` postures; no module of this package reads it to open a store.
    dpia_db_path: str | None = Field(default=None, alias="COMPLIANCE_DPIA_DB_PATH")

    #: Reported by the compliance profile check, which asks whether a recurring
    #: review sweep is switched on. This package runs no sweep: setting it starts
    #: nothing.
    post_market_sweep_enabled: bool = Field(
        default=False, alias="COMPLIANCE_POST_MARKET_SWEEP_ENABLED"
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
