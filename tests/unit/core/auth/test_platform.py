"""The platform-tenant predicate and the setting that names the platform tenant.

A deployment-wide surface is limited to credentials of the platform tenant. The
tenant is ``default`` unless ``PLATFORM_TENANT_ID`` names another, so a
single-tenant deployment is unaffected and a multi-tenant one can stop a
claim-less token (which falls back to ``default``) from holding platform power.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from baselith.core.auth.platform import (
    is_platform_user,
    platform_tenant_id,
    refusal_detail,
)
from baselith.core.auth.types import AuthRole, AuthUser
from baselith.core.config import override_config
from baselith.core.config.platform_tenant import (
    DEFAULT_PLATFORM_TENANT_ID,
    PlatformConfig,
)


def _admin(tenant_id: str = "default") -> AuthUser:
    return AuthUser(user_id="u", tenant_id=tenant_id, roles={AuthRole.ADMIN})


class TestDefaultPlatformTenant:
    def test_defaults_to_the_tenant_api_keys_and_claimless_tokens_land_in(
        self,
    ) -> None:
        assert DEFAULT_PLATFORM_TENANT_ID == "default"
        assert PlatformConfig().platform_tenant_id == "default"
        assert platform_tenant_id() == "default"

    def test_a_user_bound_to_the_default_tenant_is_a_platform_user(self) -> None:
        assert is_platform_user(_admin("default")) is True

    @pytest.mark.parametrize("tenant", ["acme", "Default", "default ", "", "system"])
    def test_every_other_tenant_is_refused(self, tenant: str) -> None:
        assert is_platform_user(_admin(tenant)) is False

    def test_no_principal_and_no_tenant_attribute_are_refused(self) -> None:
        assert is_platform_user(None) is False
        assert is_platform_user(object()) is False


class TestDedicatedPlatformTenant:
    def test_a_claimless_token_is_an_ordinary_tenant(self) -> None:
        with override_config(PlatformConfig(platform_tenant_id="platform")):
            assert is_platform_user(_admin("default")) is False

    def test_the_dedicated_tenant_holds_platform_power(self) -> None:
        with override_config(PlatformConfig(platform_tenant_id="platform")):
            assert platform_tenant_id() == "platform"
            assert is_platform_user(_admin("platform")) is True
            assert is_platform_user(_admin("acme")) is False

    def test_the_reserved_system_tenant_stays_out_of_reach(self) -> None:
        with override_config(PlatformConfig(platform_tenant_id="platform")):
            assert is_platform_user(_admin("system")) is False
        with pytest.raises(ValidationError, match="reserved"):
            PlatformConfig(platform_tenant_id="system")


class TestSetting:
    def test_binds_the_environment_variable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PLATFORM_TENANT_ID", "platform")
        assert PlatformConfig().platform_tenant_id == "platform"

    def test_the_value_is_trimmed(self) -> None:
        assert PlatformConfig(platform_tenant_id="  platform ").platform_tenant_id == (
            "platform"
        )

    @pytest.mark.parametrize("value", ["", "   "])
    def test_a_blank_id_is_unset_as_it_is_everywhere_else(self, value: str) -> None:
        """A blank ``PLATFORM_TENANT_ID=`` line in an env file must not stop the app."""
        assert PlatformConfig(platform_tenant_id=value).platform_tenant_id == "default"

    def test_an_oversized_id_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="longer than"):
            PlatformConfig(platform_tenant_id="t" * 129)

    def test_the_reserved_check_follows_the_framework_registry(self) -> None:
        from baselith.core.context import RESERVED_TENANT_IDS

        for reserved in RESERVED_TENANT_IDS:
            with pytest.raises(ValidationError, match="reserved"):
                PlatformConfig(platform_tenant_id=reserved)


def test_the_refusal_names_the_surface_and_no_tenant() -> None:
    detail = refusal_detail("plugin management")
    assert detail.startswith("plugin management")
    assert "platform-level credentials" in detail
    assert "default" not in detail
