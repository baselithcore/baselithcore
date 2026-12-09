"""A multi-tenant deployment on the default platform tenant is told so, once."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from baselith.core.api.startup_checks import _warn_shared_platform_tenant
from baselith.core.config import override_config
from baselith.core.config.platform_tenant import PlatformConfig


def _run(
    *, oidc_claim: str | None, rls: bool, platform_tenant: str = "default"
) -> MagicMock:
    security = MagicMock(oidc_tenant_claim=oidc_claim)
    storage = MagicMock(db_rls_enabled=rls)
    with (
        override_config(PlatformConfig(platform_tenant_id=platform_tenant)),
        patch("baselith.core.config.get_security_config", return_value=security),
        patch(
            "baselith.core.api.startup_checks.get_storage_config", return_value=storage
        ),
        patch("baselith.core.api.startup_checks.logger") as log,
    ):
        _warn_shared_platform_tenant()
    return log


@pytest.mark.parametrize(
    ("oidc_claim", "rls", "named"),
    [
        ("org_id", False, "OIDC_TENANT_CLAIM"),
        (None, True, "DB_RLS_ENABLED"),
        ("org_id", True, "OIDC_TENANT_CLAIM, DB_RLS_ENABLED"),
    ],
)
def test_a_multi_tenant_signal_on_the_default_platform_tenant_warns_once(
    oidc_claim: str | None, rls: bool, named: str
) -> None:
    log = _run(oidc_claim=oidc_claim, rls=rls)
    log.warning.assert_called_once()
    rendered = log.warning.call_args.args[0] % log.warning.call_args.args[1:]
    assert named in rendered
    assert "PLATFORM_TENANT_ID" in rendered
    assert "falls back" in rendered
    log.error.assert_not_called()


def test_a_single_tenant_deployment_is_left_alone() -> None:
    _run(oidc_claim=None, rls=False).warning.assert_not_called()


def test_a_dedicated_platform_tenant_is_the_fix_so_it_is_silent() -> None:
    log = _run(oidc_claim="org_id", rls=True, platform_tenant="platform")
    log.warning.assert_not_called()


def test_it_never_refuses_to_boot() -> None:
    """Advisory: a failing config read is swallowed, not raised."""
    with (
        patch("baselith.core.config.get_security_config", side_effect=RuntimeError),
        patch("baselith.core.api.startup_checks.logger"),
    ):
        _warn_shared_platform_tenant()


def test_warm_auth_singletons_runs_the_check() -> None:
    from baselith.core.api import startup_checks

    with (
        patch.object(startup_checks, "_warn_shared_platform_tenant") as warn,
        patch.object(startup_checks, "_warn_unbound_jwt_claims"),
        patch.object(startup_checks, "_warn_missing_trusted_hosts"),
    ):
        startup_checks.warm_auth_singletons()
    warn.assert_called_once()
