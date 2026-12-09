"""``enforce_auth`` writes a bounded number of rejection audit rows.

End to end through :class:`SecurityManager`: a flood of credential-less 401s or
of 403s still answers every request as before, records the first events
verbatim, and leaves one summary row per window. The unit behaviour of the
budget itself is in ``test_audit_budget``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from baselith.core.middleware._audit_budget import FORBIDDEN_BUDGET_FACTOR
from baselith.core.middleware.security import SecurityManager
from baselith.core.observability import audit as audit_module
from baselith.core.observability.audit import AuditLogger

pytestmark = [pytest.mark.unit]

LIMIT = 3


def _manager(mock_security_config: Any) -> SecurityManager:
    mock_security_config.auth_failure_limit_per_minute = LIMIT
    with patch(
        "baselith.core.middleware.rate_limiter.create_redis_client",
        side_effect=RuntimeError("no redis"),
    ):
        return SecurityManager(mock_security_config)


def _request(
    headers: dict[str, str] | None = None,
    path: str = "/secure",
    ip: str = "203.0.113.9",
) -> MagicMock:
    request = MagicMock()
    request.headers = headers or {}
    request.client.host = ip
    request.url.path = path
    request.state = MagicMock()
    request.state._auth_memo = None
    return request


def _anonymous() -> MagicMock:
    user = MagicMock()
    user.is_authenticated = False
    return user


def _user(role: str, user_id: str = "alice") -> MagicMock:
    user = MagicMock()
    user.is_authenticated = True
    user.roles = {MagicMock(value=role)}
    user.user_id = user_id
    user.tenant_id = "default"
    user.is_agent_delegated = False
    return user


async def _hammer(
    manager: SecurityManager, request: MagicMock, roles: set[str], times: int
) -> list[int]:
    statuses = []
    for _ in range(times):
        try:
            await manager.enforce_auth(
                request, allowed_roles=roles, limit_per_minute=10
            )
        except HTTPException as exc:
            statuses.append(exc.status_code)
    return statuses


class TestEnforceAuthAuditBudget:
    async def test_a_credentialless_flood_writes_a_bounded_number_of_rows(
        self, mock_security_config: Any, sink: Any
    ) -> None:
        manager = _manager(mock_security_config)
        flood = LIMIT * 10

        with patch("baselith.core.auth.manager.get_auth_manager") as get_auth:
            get_auth.return_value = AsyncMock(
                authenticate=AsyncMock(return_value=_anonymous())
            )
            statuses = await _hammer(manager, _request(), {"user"}, flood)

        # The response is untouched: every request is still a plain 401.
        assert statuses == [401] * flood
        await audit_module.flush_pending_audit_events()
        verbatim = [e for e in sink.events if e.action == "unauthorized"]
        summaries = [e for e in sink.events if e.action == "unauthorized_suppressed"]
        assert len(verbatim) == LIMIT
        assert len(summaries) == 1
        assert summaries[0].details["suppressed"] == flood - LIMIT
        # The first events carry the full evidence, as before.
        assert verbatim[0].resource == "/secure"
        assert verbatim[0].ip_address == "203.0.113.9"
        assert "user_agent" in verbatim[0].details

    async def test_the_credentialless_401_is_still_not_charged_to_authfail(
        self, mock_security_config: Any, sink: Any
    ) -> None:
        manager = _manager(mock_security_config)
        manager.rate_limiter = MagicMock(
            check=AsyncMock(), charge_pair=AsyncMock(return_value="admitted")
        )

        with patch("baselith.core.auth.manager.get_auth_manager") as get_auth:
            get_auth.return_value = AsyncMock(
                authenticate=AsyncMock(return_value=_anonymous())
            )
            await _hammer(manager, _request(), {"user"}, 3)

        manager.rate_limiter.check.assert_not_awaited()
        keys = [
            ident
            for c in manager.rate_limiter.charge_pair.await_args_list
            for ident in (c.args[0][0], c.args[1][0])
        ]
        assert keys, "the budget was never consulted"
        assert not any(k.startswith("authfail:") for k in keys)

    async def test_one_source_flooding_does_not_silence_another(
        self, mock_security_config: Any, sink: Any
    ) -> None:
        manager = _manager(mock_security_config)

        with patch("baselith.core.auth.manager.get_auth_manager") as get_auth:
            get_auth.return_value = AsyncMock(
                authenticate=AsyncMock(return_value=_anonymous())
            )
            await _hammer(manager, _request(ip="198.51.100.1"), {"user"}, LIMIT * 4)
            await _hammer(manager, _request(ip="198.51.100.2"), {"user"}, 1)

        verbatim = [e for e in sink.events if e.action == "unauthorized"]
        assert [e.ip_address for e in verbatim].count("198.51.100.2") == 1

    async def test_an_authenticated_principals_403s_are_audited_under_a_larger_budget(
        self, mock_security_config: Any, sink: Any
    ) -> None:
        manager = _manager(mock_security_config)
        flood = LIMIT * FORBIDDEN_BUDGET_FACTOR + 7

        with patch("baselith.core.auth.manager.get_auth_manager") as get_auth:
            get_auth.return_value = AsyncMock(
                authenticate=AsyncMock(return_value=_user("user"))
            )
            statuses = await _hammer(
                manager, _request({"X-API-Key": "k"}, "/admin/x"), {"admin"}, flood
            )

        assert statuses == [403] * flood
        await audit_module.flush_pending_audit_events()
        verbatim = [e for e in sink.events if e.action == "forbidden"]
        summaries = [e for e in sink.events if e.action == "forbidden_suppressed"]
        # More generous than the unauthenticated budget, and still bounded.
        assert len(verbatim) == LIMIT * FORBIDDEN_BUDGET_FACTOR > LIMIT
        assert verbatim[0].user_id == "alice"
        assert verbatim[0].details == {"roles": ["user"]}
        assert [e.details["suppressed"] for e in summaries] == [7]
        assert summaries[0].user_id == "alice"

    async def test_one_principals_403s_do_not_spend_anothers_budget(
        self, mock_security_config: Any, sink: Any
    ) -> None:
        manager = _manager(mock_security_config)
        users = iter([_user("user", "mallory")] * (LIMIT * 10) + [_user("user", "bob")])

        async def authenticate(_header: Any) -> Any:
            return next(users)

        with patch("baselith.core.auth.manager.get_auth_manager") as get_auth:
            get_auth.return_value = AsyncMock(authenticate=authenticate)
            request = _request({"X-API-Key": "k"}, "/admin/x")
            await _hammer(manager, request, {"admin"}, LIMIT * 10 + 1)

        assert [e.user_id for e in sink.events if e.action == "forbidden"].count(
            "bob"
        ) == 1

    async def test_a_logger_only_trail_costs_no_budget_check(
        self, mock_security_config: Any
    ) -> None:
        manager = _manager(mock_security_config)
        manager.rate_limiter = MagicMock(check=AsyncMock(), charge_pair=AsyncMock())
        previous = audit_module._audit_logger
        audit_module.reset_audit_logger()  # the default: logger sink only
        try:
            with patch("baselith.core.auth.manager.get_auth_manager") as get_auth:
                get_auth.return_value = AsyncMock(
                    authenticate=AsyncMock(return_value=_anonymous())
                )
                statuses = await _hammer(manager, _request(), {"user"}, LIMIT * 3)
        finally:
            audit_module._audit_logger = previous

        assert statuses == [401] * (LIMIT * 3)
        manager.rate_limiter.check.assert_not_awaited()
        manager.rate_limiter.charge_pair.assert_not_awaited()

    async def test_a_disabled_audit_logger_costs_no_budget_check(
        self, mock_security_config: Any
    ) -> None:
        manager = _manager(mock_security_config)
        manager.rate_limiter = MagicMock(check=AsyncMock(), charge_pair=AsyncMock())
        disabled = AuditLogger()
        disabled.enabled = False
        previous = audit_module._audit_logger
        audit_module.set_audit_logger(disabled)
        try:
            with patch("baselith.core.auth.manager.get_auth_manager") as get_auth:
                get_auth.return_value = AsyncMock(
                    authenticate=AsyncMock(return_value=_anonymous())
                )
                await _hammer(manager, _request(), {"user"}, 2)
        finally:
            audit_module._audit_logger = previous

        manager.rate_limiter.check.assert_not_awaited()
        manager.rate_limiter.charge_pair.assert_not_awaited()
