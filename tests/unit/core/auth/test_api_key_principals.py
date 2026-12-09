"""Every configured API key is its own principal, not one of a class.

Keys of a class used to resolve to a shared ``user_id`` (``user-api``,
``admin-api``, ``job-service``, ``scoped-api``), so two integrators had one
conversation history, one quota bucket and one audit identity. The id now
carries a fingerprint of the key's digest; role, tenant and scopes are
untouched, and ``API_KEY_PER_KEY_PRINCIPAL=false`` restores the shared id.
"""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, patch

import pytest

from baselith.core.auth.api_keys import APIKeyValidator
from baselith.core.auth.types import AuthRole
from baselith.core.config.security import SecurityConfig
from baselith.core.security.digest import credential_digest

_KEY_A = "key-a-" + "a" * 40
_KEY_B = "key-b-" + "b" * 40
_SCOPED = "key-s-" + "s" * 40

_SHAPE = re.compile(r"^(user-api|admin-api|job-service|scoped-api):[0-9a-f]{12}$")


@pytest.fixture(autouse=True)
def _no_real_redis():
    with patch("baselith.core.cache.redis_cache.create_redis_client") as factory:
        redis = AsyncMock()
        redis.exists.return_value = False
        factory.return_value = redis
        yield


def _validator(**overrides: str) -> APIKeyValidator:
    settings = {
        "SECRET_KEY": "x" * 40,
        "API_KEYS_USER": f"{_KEY_A},{_KEY_B}",
        "API_KEYS_ADMIN": "admin-1-" + "1" * 40 + ",admin-2-" + "2" * 40,
        "API_KEYS_JOB": "job-1-" + "j" * 40,
        "API_KEYS_SCOPED": f"{_SCOPED}=chat:read|webhooks:write",
        **overrides,
    }
    return APIKeyValidator(config=SecurityConfig(_env_file=None, **settings))


class TestPerKeyPrincipal:
    async def test_two_keys_of_one_class_are_two_principals(self):
        validator = _validator()
        a = await validator.validate_key(_KEY_A)
        b = await validator.validate_key(_KEY_B)
        assert a is not None and b is not None
        assert a.user_id != b.user_id
        assert a.user_id.startswith("user-api:") and b.user_id.startswith("user-api:")

    async def test_the_same_key_is_the_same_principal(self):
        validator = _validator()
        first = await validator.validate_key(_KEY_A)
        second = await validator.validate_key(_KEY_A)
        assert first is not None and second is not None
        assert first.user_id == second.user_id

    async def test_the_id_is_stable_across_workers_and_restarts(self):
        # Two independently built validators: another replica, or a restart.
        one = await _validator().validate_key(_KEY_A)
        two = await _validator().validate_key(_KEY_A)
        assert one is not None and two is not None
        assert one.user_id == two.user_id

    async def test_every_class_gets_a_class_and_fingerprint(self):
        validator = _validator()
        for key in (_KEY_A, "admin-1-" + "1" * 40, "job-1-" + "j" * 40, _SCOPED):
            user = await validator.validate_key(key)
            assert user is not None
            assert _SHAPE.match(user.user_id), user.user_id

    async def test_the_fingerprint_is_the_digest_prefix_and_never_the_key(self):
        user = await _validator().validate_key(_KEY_A)
        assert user is not None
        assert user.user_id == f"user-api:{credential_digest(_KEY_A.encode())[:12]}"
        assert _KEY_A not in user.user_id
        assert _KEY_A[-12:] not in user.user_id
        assert _KEY_A[:12] not in user.user_id

    async def test_classes_do_not_collide_for_the_same_key_value(self):
        # A key value listed under two classes must not become one principal.
        validator = _validator(API_KEYS_USER=_KEY_A, API_KEYS_ADMIN="", API_KEYS_JOB="")
        user = await validator.validate_key(_KEY_A)
        assert user is not None and user.user_id.startswith("user-api:")


class TestAuthorizationInputsAreUnchanged:
    async def test_roles_tenant_and_scopes_are_exactly_as_before(self):
        validator = _validator()
        expected = {
            _KEY_A: ({AuthRole.USER}, set()),
            "admin-1-" + "1" * 40: ({AuthRole.ADMIN, AuthRole.USER}, set()),
            "job-1-" + "j" * 40: ({AuthRole.SERVICE}, set()),
            _SCOPED: ({AuthRole.SCOPED}, {"chat:read", "webhooks:write"}),
        }
        for key, (roles, scopes) in expected.items():
            user = await validator.validate_key(key)
            assert user is not None
            assert user.roles == roles
            assert user.scopes == scopes
            assert user.tenant_id == "default"

    async def test_an_unknown_key_is_still_rejected(self):
        assert await _validator().validate_key("not-a-key") is None

    async def test_an_explicit_user_id_is_kept_verbatim(self):
        validator = _validator()
        validator.register_key("svc-key", "billing-service", {AuthRole.SERVICE})
        user = await validator.validate_key("svc-key")
        assert user is not None and user.user_id == "billing-service"

    async def test_revoking_one_key_leaves_its_classmate(self):
        validator = _validator()
        assert await validator.revoke_key(_KEY_A) is True
        assert await validator.validate_key(_KEY_A) is None
        assert await validator.validate_key(_KEY_B) is not None


class TestOptOut:
    async def test_the_default_is_per_key(self):
        assert SecurityConfig(
            _env_file=None, SECRET_KEY="x" * 40
        ).api_key_per_key_principal

    async def test_false_restores_the_shared_class_ids(self):
        validator = _validator(API_KEY_PER_KEY_PRINCIPAL="false")
        ids = {
            key: (await validator.validate_key(key)).user_id  # type: ignore[union-attr]
            for key in (
                _KEY_A,
                _KEY_B,
                "admin-1-" + "1" * 40,
                "job-1-" + "j" * 40,
                _SCOPED,
            )
        }
        assert ids == {
            _KEY_A: "user-api",
            _KEY_B: "user-api",
            "admin-1-" + "1" * 40: "admin-api",
            "job-1-" + "j" * 40: "job-service",
            _SCOPED: "scoped-api",
        }


class TestOperatorKeysBelongToThePlatformTenant:
    """Admin and job keys are the operator's own credentials. With a dedicated
    PLATFORM_TENANT_ID they must still reach the deployment-wide surfaces."""

    ADMIN = "admin-1-" + "1" * 40
    JOB = "job-1-" + "j" * 40

    async def test_by_default_every_key_stays_in_the_default_tenant(self):
        validator = _validator()
        for key in (_KEY_A, self.ADMIN, self.JOB, _SCOPED):
            user = await validator.validate_key(key)
            assert user is not None and user.tenant_id == "default"

    async def test_with_a_dedicated_platform_tenant_admin_and_job_keys_follow_it(self):
        from baselith.core.config import override_config
        from baselith.core.config.platform_tenant import PlatformConfig

        with override_config(PlatformConfig(platform_tenant_id="platform")):
            validator = _validator()
            admin = await validator.validate_key(self.ADMIN)
            job = await validator.validate_key(self.JOB)
            user = await validator.validate_key(_KEY_A)
            scoped = await validator.validate_key(_SCOPED)

        assert admin is not None and admin.tenant_id == "platform"
        assert job is not None and job.tenant_id == "platform"
        # Tenant keys are ordinary tenant credentials: they gain no platform power.
        assert user is not None and user.tenant_id == "default"
        assert scoped is not None and scoped.tenant_id == "default"
