"""The audit budget keys on the credential and on the kind of rejection.

* the 403 budget was keyed on the principal, and every API key of a role class
  maps to ONE principal, so one holder spent the budget of all the others;
* rows for "no credential" and for "a credential that did not verify" drew on
  one budget, so a credential-less flood hid the first wrong guesses.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from _audit_budget_support import (
    FORBIDDEN_ROWS,
    LIMIT,
    anonymous,
    hammer,
    manager_for,
    request_for,
    rows,
    user_for,
)

from baselith.core.middleware._audit_budget import forbidden_source
from baselith.core.observability import audit as audit_module
from baselith.core.security.digest import credential_digest

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _durable_trail(sink: Any) -> None:
    """The budget guards a durable sink; the default logger-only trail is free."""


class TestForbiddenBudgetIsPerCredential:
    """Every key of a role class is ONE principal (``user-api``, ``admin-api``)."""

    async def test_two_api_keys_of_one_class_have_independent_budgets(
        self, mock_security_config: Any, sink: Any
    ) -> None:
        manager = manager_for(mock_security_config)
        flood = [
            request_for({"X-API-Key": "key-one"}, ip="198.51.100.1")
            for _ in range(FORBIDDEN_ROWS * 3)
        ]
        quiet = [request_for({"X-API-Key": "key-two"}, ip="198.51.100.2")]

        await hammer(manager, flood, {"admin"}, user=user_for())
        statuses = await hammer(manager, quiet, {"admin"}, user=user_for())

        assert statuses == [403]
        verbatim = await rows(sink, "forbidden")
        assert [e.ip_address for e in verbatim].count("198.51.100.1") == FORBIDDEN_ROWS
        # The second key's first rejection is recorded: it is not the first
        # key's flood, whatever principal both map to.
        assert [e.ip_address for e in verbatim].count("198.51.100.2") == 1

    async def test_each_key_gets_its_own_summary_naming_it_by_fingerprint(
        self, mock_security_config: Any, sink: Any
    ) -> None:
        manager = manager_for(mock_security_config)
        for key in ("key-one", "key-two"):
            requests = [
                request_for({"X-API-Key": key}) for _ in range(FORBIDDEN_ROWS + 4)
            ]
            await hammer(manager, requests, {"admin"}, user=user_for())

        manager._audit_budget.drain()
        summaries = await rows(sink, "forbidden_suppressed")

        assert [e.details["suppressed"] for e in summaries] == [4, 4]
        sources = {e.details["source"] for e in summaries}
        assert len(sources) == 2  # distinguishable, not "default:user-api" twice
        for key in ("key-one", "key-two"):
            digest = credential_digest(key.encode())
            assert any(digest[:8] in s for s in sources)
        for source in sources:
            assert "key-one" not in source and "key-two" not in source
            assert all(
                credential_digest(k.encode()) not in source
                for k in ("key-one", "key-two")
            )

    async def test_the_limiter_key_carries_the_digest_never_the_credential(
        self, mock_security_config: Any
    ) -> None:
        manager = manager_for(mock_security_config)
        manager.rate_limiter = MagicMock(
            check=AsyncMock(), charge_pair=AsyncMock(return_value="admitted")
        )

        await hammer(
            manager,
            [request_for({"X-API-Key": "s3cret-key"})],
            {"admin"},
            user=user_for(),
        )

        keys = [
            ident
            for c in manager.rate_limiter.charge_pair.await_args_list
            for ident in (c.args[0][0], c.args[1][0])
        ]
        assert keys, "the budget was never consulted"
        assert all(k.startswith("auditbudget") for k in keys)
        assert any(credential_digest(b"s3cret-key") in k for k in keys)
        assert not any("s3cret-key" in k for k in keys)

    async def test_the_same_key_in_the_authorization_header_shares_its_budget(
        self, mock_security_config: Any, sink: Any
    ) -> None:
        manager = manager_for(mock_security_config)
        requests = [
            request_for(
                {"X-API-Key": "key-one"}
                if i % 2
                else {"Authorization": "ApiKey key-one"}
            )
            for i in range(FORBIDDEN_ROWS * 2)
        ]

        await hammer(manager, requests, {"admin"}, user=user_for())

        assert len(await rows(sink, "forbidden")) == FORBIDDEN_ROWS

    async def test_a_junk_key_header_beside_the_real_one_mints_no_budget(
        self, mock_security_config: Any, sink: Any
    ) -> None:
        """The budget follows the credential that authenticated, not a header
        the caller can vary freely."""
        manager = manager_for(mock_security_config)
        requests = [
            request_for({"Authorization": "ApiKey key-one", "X-API-Key": f"junk-{i}"})
            for i in range(FORBIDDEN_ROWS * 3)
        ]

        await hammer(manager, requests, {"admin"}, user=user_for())

        assert len(await rows(sink, "forbidden")) == FORBIDDEN_ROWS

    async def test_a_jwt_principal_still_keys_on_tenant_and_user(
        self, mock_security_config: Any, sink: Any
    ) -> None:
        manager = manager_for(mock_security_config)
        # Fresh tokens of one user share the budget; another user has its own.
        mallory = [
            request_for({"Authorization": f"Bearer tok-{i}"}, ip="198.51.100.1")
            for i in range(FORBIDDEN_ROWS * 2)
        ]
        bob = [request_for({"Authorization": "Bearer tok-b"}, ip="198.51.100.2")]

        await hammer(manager, mallory, {"admin"}, user=user_for("mallory"))
        await hammer(manager, bob, {"admin"}, user=user_for("bob"))

        verbatim = await rows(sink, "forbidden")
        assert [e.ip_address for e in verbatim].count("198.51.100.1") == FORBIDDEN_ROWS
        assert [e.ip_address for e in verbatim].count("198.51.100.2") == 1

    def test_forbidden_source_unit(self) -> None:
        user = user_for("user-api")
        digest = credential_digest(b"key-one")

        source, label = forbidden_source(user, "ApiKey key-one")
        assert digest in source and "key-one" not in source
        assert digest not in label and digest[:8] in label
        assert "user-api" in source and "user-api" in label
        # A different key of the class is a different source...
        assert forbidden_source(user, "ApiKey key-two")[0] != source
        # ...a bearer token (JWT/OIDC) is the tenant and the user, whatever it is.
        assert forbidden_source(user, "Bearer a") == forbidden_source(user, "Bearer b")
        assert forbidden_source(user, "Bearer a")[0] == "default:user-api"
        assert forbidden_source(user, None)[0] == "default:user-api"


class TestCredentialKindsAreBudgetedApart:
    async def test_a_credentialless_flood_does_not_hide_the_first_wrong_guesses(
        self, mock_security_config: Any, sink: Any
    ) -> None:
        manager = manager_for(mock_security_config)
        flood = [
            request_for({"user-agent": "flood"}, "/secure") for _ in range(LIMIT * 10)
        ]
        guesses = [
            request_for(
                {"Authorization": "Bearer wrong", "user-agent": "guess"}, "/secure"
            )
            for _ in range(LIMIT)
        ]

        await hammer(manager, flood, {"user"}, user=anonymous())
        statuses = await hammer(manager, guesses, {"user"}, user=anonymous())

        assert statuses == [401] * LIMIT  # the authfail window is not spent over it
        written = await rows(sink, "unauthorized")
        agents = [e.details["user_agent"] for e in written]
        assert agents.count("flood") == LIMIT
        assert agents.count("guess") == LIMIT  # every wrong guess is on record

    async def test_a_guessing_run_does_not_spend_the_credentialless_budget(
        self, mock_security_config: Any, sink: Any
    ) -> None:
        manager = manager_for(mock_security_config)
        guesses = [
            request_for(
                {"Authorization": "Bearer wrong", "user-agent": "guess"}, "/secure"
            )
            for _ in range(LIMIT)
        ]
        bare = [request_for({"user-agent": "bare"}, "/secure")]

        await hammer(manager, guesses, {"user"}, user=anonymous())
        await hammer(manager, bare, {"user"}, user=anonymous())

        agents = [e.details["user_agent"] for e in await rows(sink, "unauthorized")]
        assert agents.count("bare") == 1

    async def test_each_kind_summarises_under_its_own_action(
        self, mock_security_config: Any, sink: Any
    ) -> None:
        # No authfail window, so the guesses reach the audit budget in bulk.
        manager = manager_for(mock_security_config, limit=None)
        bare = [request_for() for _ in range(25)]
        guesses = [request_for({"Authorization": "Bearer wrong"}) for _ in range(27)]

        await hammer(manager, bare, {"user"}, user=anonymous())
        await hammer(manager, guesses, {"user"}, user=anonymous())
        manager._audit_budget.drain()
        await audit_module.flush_pending_audit_events()

        by_action = {
            e.action: e.details for e in sink.events if e.action.endswith("_suppressed")
        }
        assert by_action["unauthorized_suppressed"]["suppressed"] == 5
        assert by_action["invalid_credential_suppressed"]["suppressed"] == 7
        assert (
            by_action["invalid_credential_suppressed"]["kind"] == "invalid_credential"
        )
