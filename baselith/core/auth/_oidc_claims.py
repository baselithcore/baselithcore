"""Claim handling for the OIDC relying party: identity, tenant, roles, scopes.

Split out of :mod:`baselith.core.auth.oidc` (file-size cap). Everything here is a
pure function of a *verified* token's claims and the deployment's mapping
configuration; nothing here touches the network or the revocation store.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import jwt

from baselith.core.auth.types import AuthRole, AuthUser, InvalidTokenError
from baselith.core.config.security import SecurityConfig
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

# ``typ`` header values that name an ID token outright (RFC 9068 access tokens
# use ``at+jwt``; there is no registered ID-token value, these are the ones in
# the wild). A bare ``JWT`` says nothing and is accepted.
_ID_TOKEN_TYPS = frozenset({"id_token", "id_token+jwt", "id+jwt"})


class OIDCClaimsMixin:
    """Maps verified IdP claims to a framework identity.

    Expects the host class to provide ``_config``.
    """

    _config: SecurityConfig

    @staticmethod
    def _refuse_id_token(token: str, payload: dict[str, Any]) -> None:
        """Reject a token that identifies itself as an ID token.

        An ID token is addressed to the *client*, to prove who signed in; it is
        not a credential for an API. Only unambiguous markers count, because
        providers disagree on ``typ`` and an access token without one must
        keep working: ``at_hash``/``c_hash`` exist only in ID tokens, an
        ``id_token`` header ``typ`` says so outright, and Keycloak labels its
        ID tokens ``typ: ID`` in the payload (access tokens: ``Bearer``).
        RFC 9068 access tokens (``typ: at+jwt``) are the positive case and
        pass.
        """
        try:
            header_typ = str(jwt.get_unverified_header(token).get("typ") or "")
        except jwt.InvalidTokenError:
            header_typ = ""
        header_typ = header_typ.lower().removeprefix("application/")
        marker = None
        if header_typ in _ID_TOKEN_TYPS:
            marker = "typ_header"
        elif str(payload.get("typ") or "").lower() == "id":
            marker = "typ_claim"
        elif "at_hash" in payload or "c_hash" in payload:
            marker = "hash_claim"
        if marker:
            logger.warning("oidc_id_token_refused", marker=marker)
            raise InvalidTokenError("Invalid OIDC token")

    def _identity(self, payload: dict[str, Any]) -> str:
        """The identity the token asserts (``OIDC_USERNAME_CLAIM``, else ``sub``)."""
        c = self._config
        user_id = str(payload.get(c.oidc_username_claim) or payload.get("sub") or "")
        if not user_id:
            raise InvalidTokenError(
                f"OIDC token missing identity claim '{c.oidc_username_claim}'"
            )
        return user_id

    def _build_user(self, payload: dict[str, Any]) -> AuthUser:
        """Translate verified IdP claims into a framework identity."""
        c = self._config
        user_id = self._identity(payload)

        roles = self._map_roles(payload.get(c.oidc_roles_claim))
        scopes = self._extract_scopes(payload.get(c.oidc_scopes_claim))
        tenant_id = self._tenant_of(payload, user_id)
        exp = payload.get("exp")
        return AuthUser(
            user_id=user_id,
            tenant_id=tenant_id,
            roles=roles,
            scopes=scopes,
            email=payload.get("email"),
            token_id=payload.get("jti"),
            expires_at=(datetime.fromtimestamp(float(exp), tz=UTC) if exp else None),
            metadata=payload,
        )

    def _tenant_of(self, payload: dict[str, Any], user_id: str) -> str:
        """The tenant the token places the identity in.

        With ``OIDC_TENANT_CLAIM`` unset the deployment is single-tenant and
        everyone is ``default``. With it set, a token that lacks the claim (or
        carries something that is not a plain value) is refused rather than
        defaulted: ``default`` is the operator's own tenant, and an identity the
        provider did not place anywhere must not land there.
        """
        claim = self._config.oidc_tenant_claim
        if not claim:
            return "default"
        raw = payload.get(claim)
        if (
            isinstance(raw, bool)
            or not isinstance(raw, (str, int))
            or not str(raw).strip()
        ):
            # The claim *name* is configuration and safe to log; the 401 text
            # stays generic so a caller cannot probe which claim is expected.
            logger.warning("oidc_tenant_claim_missing", claim=claim)
            raise InvalidTokenError("Invalid OIDC token")
        return str(raw).strip()

    def _map_roles(self, raw: Any) -> set[AuthRole]:
        """Map IdP role strings to AuthRole via OIDC_ROLE_MAP, with a default."""
        idp_roles: list[str] = []
        if isinstance(raw, str):
            idp_roles = [raw]
        elif isinstance(raw, (list, tuple, set)):
            idp_roles = [str(r) for r in raw]

        mapped: set[AuthRole] = set()
        for idp_role in idp_roles:
            app_role = self._config.oidc_role_map.get(idp_role)
            if app_role is None:
                continue
            try:
                mapped.add(AuthRole(app_role))
            except ValueError:
                logger.warning("oidc_unknown_mapped_role: %s", app_role)

        if not mapped:
            try:
                mapped.add(AuthRole(self._config.oidc_default_role))
            except ValueError:
                mapped.add(AuthRole.USER)
        return mapped

    @staticmethod
    def _extract_scopes(raw: Any) -> set[str]:
        """Read scopes from a space-delimited OAuth string or a JSON array."""
        if isinstance(raw, str):
            return {s.strip().lower() for s in raw.split() if s.strip()}
        if isinstance(raw, (list, tuple, set)):
            return {str(s).strip().lower() for s in raw if str(s).strip()}
        return set()


__all__ = ["OIDCClaimsMixin"]
