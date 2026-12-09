"""Builders shared by the audit-budget tests (``test_audit_budget_*``)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

from baselith.core.middleware._audit_budget import FORBIDDEN_BUDGET_FACTOR
from baselith.core.middleware._security_metrics import SECURITY_EVENTS
from baselith.core.middleware.rate_limiter import RateLimiter
from baselith.core.middleware.security import SecurityManager
from baselith.core.observability import audit as audit_module

LIMIT = 3
WINDOW = 60
FORBIDDEN_ROWS = LIMIT * FORBIDDEN_BUDGET_FACTOR


def counter(reason: str) -> float:
    return float(SECURITY_EVENTS.labels(reason=reason)._value.get())


def limiter_for(redis_down: bool = False, fail_mode: str = "open") -> RateLimiter:
    with patch("baselith.core.middleware.rate_limiter.get_security_config") as cfg:
        cfg.return_value.rate_limit_fail_mode = fail_mode
        limiter = RateLimiter()
    if redis_down:
        limiter._redis = AsyncMock()
        limiter._rate_limit_script = AsyncMock(side_effect=ConnectionError("down"))
        limiter._charge_pair_script = AsyncMock(side_effect=ConnectionError("down"))
        limiter._charge_pair_client = limiter._redis
    else:
        limiter._redis = None
    return limiter


def config_for(limit: int | None = LIMIT) -> Any:
    return SimpleNamespace(
        auth_failure_limit_per_minute=limit, rate_limit_window_seconds=WINDOW
    )


def manager_for(config: Any, limit: int | None = LIMIT) -> SecurityManager:
    config.auth_failure_limit_per_minute = limit
    with patch(
        "baselith.core.middleware.rate_limiter.create_redis_client",
        side_effect=RuntimeError("no redis"),
    ):
        return SecurityManager(config)


def request_for(
    headers: dict[str, str] | None = None,
    path: str = "/admin/x",
    ip: str = "203.0.113.9",
) -> MagicMock:
    request = MagicMock()
    request.headers = headers or {}
    request.client.host = ip
    request.url.path = path
    request.state = MagicMock()
    request.state._auth_memo = None
    return request


def anonymous() -> MagicMock:
    user = MagicMock()
    user.is_authenticated = False
    return user


def user_for(user_id: str = "user-api", role: str = "user") -> MagicMock:
    user = MagicMock()
    user.is_authenticated = True
    user.roles = {MagicMock(value=role)}
    user.user_id = user_id
    user.tenant_id = "default"
    user.is_agent_delegated = False
    return user


async def hammer(
    manager: SecurityManager,
    requests: list[MagicMock],
    roles: set[str],
    *,
    user: Any,
) -> list[int]:
    statuses = []
    with patch("baselith.core.auth.manager.get_auth_manager") as get_auth:
        get_auth.return_value = AsyncMock(authenticate=AsyncMock(return_value=user))
        for request in requests:
            try:
                await manager.enforce_auth(request, roles, limit_per_minute=10)
            except HTTPException as exc:
                statuses.append(exc.status_code)
    return statuses


async def rows(sink: Any, action: str) -> list[Any]:
    await audit_module.flush_pending_audit_events()
    return [e for e in sink.events if e.action == action]
