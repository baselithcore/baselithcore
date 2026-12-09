"""Token *minting*: assembling a claim set and handing it to the key ring.

Split out of ``baselith.core.auth.jwt`` to keep that module under the file-size cap.
The seam is issuance vs. verification: everything here builds a payload from
the handler's own configuration and signs it, and nothing here reads Redis,
the verify cache or the blacklist. The semantics are unchanged — ``jwt.py``
mixes this into :class:`~baselith.core.auth.jwt.JWTHandler`, so ``create_token`` and
``create_refresh_token`` remain methods on the handler exactly as before.

The recurring rule in both methods is that security-bearing claims are
*parameters*, never ``extra_claims`` entries: ``exp``, ``tenant_id``, ``act``
and ``family`` all decide something an attacker would like to decide, so they
are stripped from caller-supplied extras (see ``baselith.core.auth._jwt_claims``) and
threaded explicitly instead.

``tenant_id`` carries one extra rule: the framework's reserved identities
(:data:`baselith.core.context.RESERVED_TENANT_IDS`) can never be minted. ``system`` is
what maintenance work binds, and migration ``010_system_tenant_rls_exemption``
grants it visibility of every tenant's row, so a token asserting it would be a
total-access credential. The request boundary refuses such a claim on arrival;
refusing it at *issuance* is the stronger half — a claim that cannot be minted
does not depend on every consumer remembering to check it.
"""

from __future__ import annotations

import secrets
import time
from typing import Any

from baselith.core.auth._jwt_claims import _sanitize_extra_claims
from baselith.core.auth._jwt_keys import JWTKeyRing
from baselith.core.auth.types import AuthRole
from baselith.core.context import ReservedTenantError, is_reserved_tenant


class TokenIssuanceMixin:
    """Access- and refresh-token minting, mixed into ``JWTHandler``.

    Expects the host class to provide ``_keyring``, ``_token_lifetime``,
    ``_refresh_lifetime``, ``_issuer`` and ``_audience``.
    """

    _keyring: JWTKeyRing
    _token_lifetime: int
    _refresh_lifetime: int
    _refresh_absolute_lifetime: int
    _issuer: str | None
    _audience: str | None

    def create_token(
        self,
        user_id: str,
        roles: set[AuthRole] | None = None,
        extra_claims: dict[str, Any] | None = None,
        scopes: set[str] | None = None,
        lifetime: int | None = None,
        token_epoch: int | None = None,
        tenant_id: str | None = None,
        act: dict[str, Any] | None = None,
    ) -> str:
        """
        Create an access token.

        Args:
            user_id: User identifier
            roles: User roles
            extra_claims: Additional token claims
            scopes: Explicit capability scopes to embed (``resource:action``).
                Optional; role-derived scopes are computed at check time.
            lifetime: Access-token lifetime in seconds for this token only.
                Overrides the handler default (``token_lifetime``). This is a
                first-class parameter because ``exp`` is a reserved claim and is
                stripped from ``extra_claims`` — callers needing a bounded TTL
                (e.g. impersonation) must pass it here, not via ``extra_claims``.
                Values are clamped to at least 1 second; ``None`` uses the default.
            token_epoch: The user's current token epoch, embedded as ``tv``.
                Resolved by ``AuthManager`` rather than here because reading it
                is async and this method is not. Omitted, the token carries no
                epoch and is simply not covered by bulk invalidation.
            tenant_id: Tenant the token asserts. First-class because ``tenant_id``
                is a reserved claim (the isolation boundary) and is stripped from
                ``extra_claims`` — callers must pass it here, not via extras.
            act: RFC 8693 actor claim for a delegated/impersonation token.
                First-class because ``act`` is reserved (it decides
                re-delegation refusal and capability-only adjudication) and is
                stripped from ``extra_claims``.

        Returns:
            Encoded token string
        """
        now = int(time.time())
        token_id = secrets.token_hex(8)

        effective_lifetime = (
            self._token_lifetime if lifetime is None else max(1, int(lifetime))
        )
        payload: dict[str, Any] = {
            "sub": user_id,
            "iat": now,
            "exp": now + effective_lifetime,
            "jti": token_id,
            "roles": [r.value for r in (roles or {AuthRole.USER})],
        }
        if scopes:
            payload["scopes"] = sorted(scopes)
        if token_epoch is not None:
            # Stamped even at 0. Skipping the claim for the initial epoch
            # would leave every token minted before a user's *first* bump
            # indistinguishable from a legacy token, and therefore immune
            # to that bump — the one that usually matters most.
            payload["tv"] = token_epoch
        if is_reserved_tenant(tenant_id):
            raise ReservedTenantError(
                f"'{tenant_id}' is a reserved tenant identifier and cannot be "
                "asserted by a token. It belongs to the framework's own "
                "maintenance context."
            )
        if tenant_id:
            payload["tenant_id"] = tenant_id
        if act:
            payload["act"] = act
        if self._issuer:
            payload["iss"] = self._issuer
        if self._audience:
            payload["aud"] = self._audience
        safe_extra = _sanitize_extra_claims(extra_claims)
        if safe_extra:
            payload.update(safe_extra)

        return self._keyring.encode(payload)

    def create_refresh_token(
        self,
        user_id: str,
        roles: set[AuthRole] | None = None,
        tenant_id: str | None = None,
        extra_claims: dict[str, Any] | None = None,
        *,
        family: str | None = None,
        token_epoch: int | None = None,
        family_started_at: int | None = None,
    ) -> str:
        """Create a refresh token, optionally preserving auth context.

        Args:
            user_id: User identifier.
            roles: Roles to preserve across rotation.
            tenant_id: Tenant to preserve across rotation.
            extra_claims: Additional claims (reserved keys are dropped).
            family: Rotation-lineage id. Internal — ``rotate_refresh_token``
                threads the consumed token's family through so reuse of ANY
                ancestor revokes the whole lineage. A fresh login leaves it
                ``None`` and the new token starts its own family (= its jti).
            token_epoch: The user's current token epoch, embedded as ``tv`` so
                "sign out everywhere" (``bump_user_epoch``) reaches this token
                too. Resolving it is async, so call
                :meth:`~baselith.core.auth.jwt.JWTHandler.issue_refresh_token`
                instead of passing it by hand. Omitted, the token is covered
                only by the weaker legacy rule (see
                :meth:`~baselith.core.auth._token_epoch.TokenEpochMixin.untagged_refresh_allowed`).
            family_started_at: Unix time the lineage began (the login).
                Internal — rotation threads it through so the absolute lifetime
                (``JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS``) is measured from the
                login, not from the latest rotation. A fresh login leaves it
                ``None`` and the lineage starts now.
        """
        now = int(time.time())
        token_id = secrets.token_hex(8)
        started_at = now if family_started_at is None else int(family_started_at)
        expires_at = now + self._refresh_lifetime
        if self._refresh_absolute_lifetime > 0:
            # The token itself never claims more than the lineage may have, so a
            # verifier that only reads ``exp`` agrees with the rotation check.
            expires_at = min(expires_at, started_at + self._refresh_absolute_lifetime)
        payload: dict[str, Any] = {
            "sub": user_id,
            "iat": now,
            "exp": expires_at,
            "jti": token_id,
            "type": "refresh",
            "family": family or token_id,
            "family_iat": started_at,
        }
        if token_epoch is not None:
            # Stamped even at 0, for the reason given in ``create_token``.
            payload["tv"] = token_epoch
        if roles:
            payload["roles"] = [r.value for r in roles]
        if is_reserved_tenant(tenant_id):
            raise ReservedTenantError(
                f"'{tenant_id}' is a reserved tenant identifier and cannot be "
                "asserted by a token. It belongs to the framework's own "
                "maintenance context."
            )
        if tenant_id:
            payload["tenant_id"] = tenant_id
        if self._issuer:
            payload["iss"] = self._issuer
        if self._audience:
            payload["aud"] = self._audience
        safe_extra = _sanitize_extra_claims(extra_claims)
        if safe_extra:
            payload.update(safe_extra)
        return self._keyring.encode(payload)


__all__ = ["TokenIssuanceMixin"]
