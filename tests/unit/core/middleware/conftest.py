"""Shared fixtures for core middleware unit tests."""

from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from baselith.core.config import SecurityConfig
from baselith.core.middleware import _audit_budget
from baselith.core.observability import audit as audit_module
from baselith.core.observability.audit import AuditEvent, AuditLogger


@pytest.fixture
def mock_security_config():
    config = MagicMock(spec=SecurityConfig)
    config.secret_key = "test-secret"
    config.admin_pass = "admin123"
    config.admin_pass_hashed = None
    config.api_keys_admin = {"key-admin"}
    config.api_keys_job = {"key-job"}
    config.api_keys_user = {"key-user"}
    config.auth_required = True
    config.rate_limit_window_seconds = 60
    config.rate_limit_user_per_minute = 10
    config.rate_limit_admin_per_minute = 100
    config.rate_limit_job_per_minute = 100
    config.auth_failure_limit_per_minute = 20
    config.security_headers_enabled = True
    config.frame_options = "DENY"
    config.content_security_policy = "default-src 'self'"
    config.permissions_policy = None
    config.cross_origin_opener_policy = "same-origin-allow-popups"
    config.cross_origin_resource_policy = "same-origin"
    config.enable_hsts = False
    config.hsts_max_age = 31536000
    return config


@pytest.fixture
def idem_verified_credentials(monkeypatch):
    """Treat every credential as valid for the idempotency layer, except ones
    containing ``invalid`` (which resolve to the anonymous user, exactly as
    ``AuthManager.authenticate`` answers a bad credential).

    Idempotency only replays/stores for a credential that verifies; its unit
    tests exercise the replay machinery, not token verification."""
    from baselith.core.auth import AuthRole, AuthUser
    from baselith.core.middleware import _idempotency_replay
    from baselith.core.middleware._auth_memo import effective_auth_header

    async def _resolve(scope):
        header = effective_auth_header(scope)
        if not header:
            return None
        if "invalid" in header:
            return AuthUser(user_id="anonymous", roles={AuthRole.ANONYMOUS})
        return AuthUser(user_id=f"u-{header}", roles={AuthRole.USER})

    monkeypatch.setattr(_idempotency_replay, "resolve_user", _resolve)


class AuditSink:
    """An audit sink that keeps what it was given."""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    async def write(self, event: AuditEvent) -> None:
        self.events.append(event)


@pytest.fixture(autouse=True)
def _isolated_budgets() -> Iterator[None]:
    """No aggregate outlives its test: the shutdown drain reaches every live
    budget, so a leftover one would be emitted into a later test's sink."""

    def _forget() -> None:
        for budget in list(_audit_budget._LIVE):
            for burst in budget._bursts.values():
                burst.handle.cancel()
            budget._bursts.clear()
        _audit_budget._LIVE.clear()

    _forget()
    yield
    _forget()


@pytest.fixture
def sink() -> Iterator[AuditSink]:
    """A global audit logger with one recording sink."""
    recording = AuditSink()
    audit_logger = AuditLogger([recording])
    previous = audit_module._audit_logger
    audit_module.set_audit_logger(audit_logger)
    try:
        yield recording
    finally:
        audit_module._audit_logger = previous


@pytest.fixture(autouse=True)
def _fresh_quiet_log() -> None:
    """Warnings throttled to once a minute start every test un-throttled."""
    from baselith.core.middleware import _quiet_log

    _quiet_log.reset()
