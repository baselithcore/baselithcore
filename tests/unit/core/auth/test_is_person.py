"""Which authenticated identities are one human being, acting in person."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from baselith.core.auth import AgentPrincipal, AuthRole, AuthUser, principal_from_user
from baselith.core.auth.api_keys import APIKeyValidator
from baselith.core.auth.jwt import JWTHandler

pytestmark = [pytest.mark.unit]


@pytest.mark.parametrize(
    "claims",
    [
        {},
        {"allowed_tabs": ["chat"]},
        # A person's token names the client it was issued to, not as its subject.
        {"sub": "ann", "azp": "web-app", "client_id": "web-app"},
        {"sub": "ann", "gty": "password", "preferred_username": "ann"},
        {"sub": "ann", "act": None},
        {"ver": "2.0", "sub": "pairwise", "oid": "0f3a", "azp": "b1", "scp": "chat"},
        # Claims of a type no provider sends must not raise.
        {"sub": ["ann"], "azp": ["ann"], "preferred_username": 5},
    ],
)
def test_a_person(claims) -> None:
    user = AuthUser("ann", metadata=claims)
    assert user.is_person
    assert principal_from_user(user).person


@pytest.mark.parametrize(
    "claims",
    [
        {"sub": "billing", "client_id": "billing"},
        {"sub": "billing", "azp": "billing"},
        {"sub": "billing", "appid": "billing"},
        {"sub": "billing", "cid": "billing"},
        {"sub": "billing@clients", "azp": "billing"},
        {"sub": "0f3a", "gty": "client-credentials"},
        {"sub": "0f3a", "idtyp": "app"},
        # Entra ID without the optional ``idtyp``, versions 1 and 2 of the token.
        {"ver": "1.0", "sub": "0f3a", "oid": "0f3a", "appid": "b1", "roles": ["R"]},
        {"ver": "2.0", "sub": "0f3a", "oid": "0f3a", "azp": "b1", "roles": ["R"]},
        {"sub": "0f3a", "preferred_username": "service-account-billing"},
        {"auth_method": "api_key"},
        # Somebody acting for Ann: an agent, an administrator.
        {"sub": "ann", "act": {"sub": "agent", "client_id": "agent"}},
        {"sub": "ann", "act": {"sub": "root"}},
        {"sub": "ann", "act": {}},
    ],
)
def test_not_a_person(claims) -> None:
    user = AuthUser("ann", metadata=claims)
    assert not user.is_person
    assert not principal_from_user(user).person


@pytest.mark.parametrize("role", ["anonymous", "service", "job", "scoped"])
def test_one_machine_role_is_enough(role) -> None:
    assert not AuthUser("ann", roles={AuthRole.USER, AuthRole(role)}).is_person


@pytest.mark.parametrize("role", ["user", "admin", "guest"])
def test_the_roles_people_have(role) -> None:
    assert AuthUser("ann", roles={AuthRole(role)}).is_person


async def test_a_key_registered_like_a_person_is_still_a_key() -> None:
    validator = APIKeyValidator()
    validator.register_key("a-key-registered-by-hand", "ann", {AuthRole.USER})
    user = await validator.validate_key("a-key-registered-by-hand")
    assert user is not None and user.user_id == "ann"
    assert not user.is_person


def test_a_record_says_so_or_it_is_not() -> None:
    record = AgentPrincipal(user_id="ann", person=True).to_dict()
    assert AgentPrincipal.from_dict(record).person
    for said in (None, "true", 1, False):
        assert not AgentPrincipal.from_dict({**record, "person": said}).person


async def test_the_token_of_a_sign_in_is_a_persons() -> None:
    with patch("baselith.core.auth.jwt.create_redis_client"):
        handler = JWTHandler(secret_key="a-test-secret-with-at-least-thirty-two-chars")
    live = AsyncMock(return_value=(False, False, True))
    with patch.object(handler, "_revocation_state", live):
        user = await handler.verify_token(handler.create_token("ann"))
    assert user.metadata["sub"] == "ann"
    assert user.is_person
