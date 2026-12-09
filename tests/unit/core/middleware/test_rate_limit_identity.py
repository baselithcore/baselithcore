"""The per-minute request limit follows the credential that authenticated.

``enforce_auth`` keyed the request limiter on the ``X-API-Key`` header whenever
one was present, even when the request authenticated through ``Authorization:
ApiKey <key>``. A holder of one valid key could then send ``X-API-Key: <anything
different>`` on every request and get a fresh bucket each time, which is no
limit at all. The bucket is now derived from the header that authenticated.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from _audit_budget_support import manager_for, request_for, user_for

from baselith.core.security.digest import credential_digest

pytestmark = [pytest.mark.unit]


async def _identifiers(headers_list: list[dict[str, str]], config: Any) -> list[str]:
    manager = manager_for(config)
    seen: list[str] = []

    async def _check(identifier: str, limit: int | None, window: int) -> None:
        seen.append(identifier)

    manager.rate_limiter.check = AsyncMock(side_effect=_check)  # type: ignore[method-assign]
    with patch("baselith.core.auth.manager.get_auth_manager") as get_auth:
        get_auth.return_value = AsyncMock(
            authenticate=AsyncMock(return_value=user_for("user-api"))
        )
        for headers in headers_list:
            await manager.enforce_auth(
                request_for(headers), {"user"}, limit_per_minute=10
            )
    return seen


async def test_a_junk_key_header_beside_an_authorization_key_does_not_mint_buckets(
    mock_security_config: Any,
) -> None:
    seen = await _identifiers(
        [
            {"Authorization": "ApiKey key-one", "X-API-Key": f"junk-{i}"}
            for i in range(5)
        ],
        mock_security_config,
    )

    assert len(set(seen)) == 1
    assert seen[0].endswith(f":api:{credential_digest(b'key-one')}")


async def test_the_x_api_key_header_alone_keeps_its_bucket(
    mock_security_config: Any,
) -> None:
    seen = await _identifiers([{"X-API-Key": "key-one"}], mock_security_config)

    assert seen == [f"default:user:api:{credential_digest(b'key-one')}"]


async def test_two_different_keys_have_two_buckets(mock_security_config: Any) -> None:
    seen = await _identifiers(
        [{"X-API-Key": "key-one"}, {"Authorization": "ApiKey key-two"}],
        mock_security_config,
    )

    assert len(set(seen)) == 2


async def test_an_authorization_key_alone_is_a_per_key_bucket_not_a_per_ip_one(
    mock_security_config: Any,
) -> None:
    """It used to fall through to the client-address bucket."""
    seen = await _identifiers(
        [{"Authorization": "ApiKey key-one"}], mock_security_config
    )

    assert seen == [f"default:user:api:{credential_digest(b'key-one')}"]


async def test_a_bearer_token_still_keys_on_the_user(mock_security_config: Any) -> None:
    seen = await _identifiers(
        [{"Authorization": f"Bearer tok-{i}"} for i in range(3)], mock_security_config
    )

    assert seen == ["default:user:jwt:user-api"] * 3
