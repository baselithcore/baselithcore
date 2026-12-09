"""
Platform tenant configuration.

Names the tenant whose credentials may operate the deployment-wide control
plane (plugin management, the Backstage export, indexing, the status page, the
compliance registers, the retention sweep). Every other tenant's credentials are
refused there, whatever their role.
"""

import logging

from pydantic import Field, field_validator
from pydantic_settings import SettingsConfigDict

from baselith.core.config._aliased import AliasedSettings
from baselith.core.config.overrides import overridable

logger = logging.getLogger(__name__)

#: The platform tenant of a deployment that never named one. Single-tenant
#: deployments, API keys and claim-less tokens all resolve to it, so the default
#: changes nothing for them.
DEFAULT_PLATFORM_TENANT_ID = "default"

#: Longest accepted id. Tenant ids end up in cache keys and log lines.
MAX_PLATFORM_TENANT_ID_CHARS = 128


class PlatformConfig(AliasedSettings):
    """Which tenant's credentials hold platform (deployment-wide) power."""

    model_config = SettingsConfigDict(case_sensitive=False, extra="ignore")

    # The literal, not DEFAULT_PLATFORM_TENANT_ID: the generated settings
    # reference reads the source and would print the constant's name.
    platform_tenant_id: str = Field(
        default="default",
        alias="PLATFORM_TENANT_ID",
        description=(
            "Tenant whose credentials may operate the deployment-wide control "
            "plane. A credential bound to any other tenant gets 403 there, "
            "whatever its role. The default 'default' is where API keys and "
            "tokens without a tenant claim land, which suits a single-tenant "
            "deployment. In a multi-tenant one set a dedicated id (for example "
            "'platform'): a claim-less token then falls back to 'default' and "
            "is an ordinary tenant with no platform power. Credentials must "
            "carry the id (a JWT or OIDC tenant claim equal to it); the "
            "framework-reserved 'system' tenant is refused."
        ),
    )

    @field_validator("platform_tenant_id")
    @classmethod
    def _valid_tenant_id(cls, value: str) -> str:
        """Trim the id and refuse an empty, oversized or reserved one."""
        from baselith.core.context import is_reserved_tenant

        tenant = value.strip()
        if not tenant:
            # A blank line in an env file means "unset", as everywhere else.
            return DEFAULT_PLATFORM_TENANT_ID
        if len(tenant) > MAX_PLATFORM_TENANT_ID_CHARS:
            raise ValueError(
                f"PLATFORM_TENANT_ID is longer than {MAX_PLATFORM_TENANT_ID_CHARS} "
                "characters"
            )
        if is_reserved_tenant(tenant):
            raise ValueError(
                "PLATFORM_TENANT_ID names a framework-reserved tenant, which no "
                "credential may assert"
            )
        return tenant


_platform_config: PlatformConfig | None = None


@overridable(PlatformConfig)
def get_platform_config() -> PlatformConfig:
    """Get or create the global platform-tenant configuration instance."""
    global _platform_config
    if _platform_config is None:
        _platform_config = PlatformConfig()
        logger.info(
            "Initialized PlatformConfig (platform_tenant_id=%s)",
            _platform_config.platform_tenant_id,
        )
    return _platform_config


__all__ = [
    "DEFAULT_PLATFORM_TENANT_ID",
    "MAX_PLATFORM_TENANT_ID_CHARS",
    "PlatformConfig",
    "get_platform_config",
]
