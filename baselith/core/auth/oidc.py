"""
Federated SSO via OpenID Connect (OIDC) bearer-token verification.

Lets BaselithCore accept access/ID tokens minted by an external identity
provider (Okta, Auth0, Azure AD, Keycloak, …) instead of — or alongside — its
own HS256 tokens. The provider's public keys are fetched from its JWKS endpoint
(discovered from ``{issuer}/.well-known/openid-configuration`` unless an explicit
URL is configured) and the token's RS256/ES256 signature, ``iss`` and ``aud``
are validated with PyJWT.

The feature is **opt-in** (``OIDC_ENABLED``) and **additive**: when disabled the
verifier reports ``is_configured == False`` and :class:`AuthManager` never calls
it, so local JWT / API-key authentication is unchanged.

Claim → identity mapping is configurable per IdP:

* ``OIDC_USERNAME_CLAIM`` (default ``sub``) → ``AuthUser.user_id``
* ``OIDC_ROLES_CLAIM`` (default ``roles``) → roles, translated through
  ``OIDC_ROLE_MAP`` to :class:`~baselith.core.auth.types.AuthRole` values
* ``OIDC_SCOPES_CLAIM`` (default ``scope``) → explicit capability scopes
  (OAuth's space-delimited ``scope`` string and JSON arrays both supported)
* ``OIDC_TENANT_CLAIM`` (optional) → ``AuthUser.tenant_id``. When it is
  configured a token that does not carry it is **refused**: falling back to the
  operator's own ``default`` tenant would land an identity the provider never
  placed in one inside the tenant that holds the deployment's own data.

Hardening the relying party applies on top of signature/``iss``/``aud``:

* the issuer, the JWKS URL and the discovered ``jwks_uri`` must be ``https``
  (plain ``http`` only for a loopback host), and the discovery document's own
  ``issuer`` must equal the configured one (OIDC Discovery §4.3);
* discovery and JWKS bodies are read with a size cap;
* the cached JWKS is refreshed after ``OIDC_JWKS_MAX_AGE_SECONDS`` so a key the
  provider withdrew stops verifying without a restart. The refresh is
  stale-while-revalidate (:mod:`baselith.core.auth._oidc_jwks`): the old set
  keeps serving while one background fetch replaces it, so a slow or
  unreachable provider never stalls or signs out the requests already holding a
  usable set;
* a token can be revoked locally (``revoke_token``, ``revoke_user``, and
  ``AuthManager.revoke_user_tokens`` through the shared per-user stamp), see
  :mod:`baselith.core.auth._oidc_revocation`;
* an ID token presented as a bearer credential is refused when the token itself
  says it is one (``at_hash``/``c_hash``, an ``id_token`` ``typ``, Keycloak's
  ``typ: ID``). A token that carries no such marker is accepted as before.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import jwt

from baselith.core.auth._oidc_claims import OIDCClaimsMixin
from baselith.core.auth._oidc_http import (
    BOUNDED_ACCEPT_ENCODING,
    insecure_url_reason,
    read_bounded_response,
)
from baselith.core.auth._oidc_jwks import (
    _JWKS_REFRESH_COOLDOWN_S,  # noqa: F401  (re-export: tests import it from here)
    OIDCJWKSMixin,
)
from baselith.core.auth._oidc_revocation import (
    OIDCRevocationLedger,
    RevocationStoreError,
)
from baselith.core.auth._verify_cache import VerifiedTokenCache
from baselith.core.auth.types import AuthUser, InvalidTokenError
from baselith.core.config.security import SecurityConfig, get_security_config
from baselith.core.config.token_lifecycle import (
    TokenLifecycleConfig,
    get_token_lifecycle_config,
)
from baselith.core.observability.logging import get_logger
from baselith.core.security.digest import credential_digest
from baselith.core.security.ssrf import assert_url_safe, resolve_pinned_target
from baselith.core.utils.logsafe import sanitize_log_value

logger = get_logger(__name__)

# Discovery document suffix per the OIDC spec.
_DISCOVERY_SUFFIX = "/.well-known/openid-configuration"
# Bound the discovery/JWKS HTTP calls so a slow IdP cannot hang a request.
_DISCOVERY_TIMEOUT_S = 5.0


def _assert_issuer_safe(issuer: str) -> None:
    """Reject an issuer/JWKS URL that resolves to an internal target.

    The OIDC issuer comes from config, but the JWKS URI it hands back from
    the discovery document is attacker-influenced if the issuer (or its DNS)
    is ever compromised, so both are screened the same way before any
    outbound request is made.

    Raises:
        SsrfError: If the URL is not a safe outbound target.
    """
    assert_url_safe(issuer)


def _pinned_get(url: str, *, timeout: float) -> httpx.Response:
    """GET ``url`` through the SSRF-pinned path.

    Every OIDC HTTP call (discovery document, JWKS) must go through this
    helper rather than a bare ``httpx.get``/``urlopen``: resolving the host
    once (to validate) and connecting separately (unpinned) leaves a
    DNS-rebinding TOCTOU window — an attacker-controlled or compromised IdP
    DNS can answer safe at validation time and internal at connect time.
    ``resolve_pinned_target`` resolves once and the connection is made to
    that exact verified IP, with ``Host``/SNI set to the original hostname.

    Raises:
        SsrfError: If the URL is not a safe outbound target.
        BodyTooLargeError: If the decoded body exceeds the size cap.
    """
    pinned_url, host = resolve_pinned_target(url)
    with httpx.Client() as client:
        with client.stream(
            "GET",
            pinned_url,
            # Only encodings the capped reader can inflate under the cap.
            headers={"Host": host, "Accept-Encoding": BOUNDED_ACCEPT_ENCODING},
            extensions={"sni_hostname": host},
            timeout=timeout,
        ) as response:
            # Streamed and capped: a discovery/JWKS body is a few kilobytes,
            # and a token with an unknown ``kid`` makes this call reachable
            # without credentials. The cap is on decoded bytes, enforced while
            # inflating, so a compressed bomb is bounded too.
            body = read_bounded_response(response)
            return httpx.Response(
                response.status_code, content=body, request=response.request
            )


class OIDCVerifier(OIDCJWKSMixin, OIDCClaimsMixin):
    """Verifies bearer tokens issued by an external OIDC provider.

    Signing keys are resolved lazily from the JWKS document and cached, with the
    refresh policy described in :mod:`baselith.core.auth._oidc_jwks`: a set older
    than ``OIDC_JWKS_MAX_AGE_SECONDS`` keeps serving while exactly one background
    fetch replaces it (a provider outage must not sign everyone out, and a slow
    one must not stall anyone), a set past the 24 h hard ceiling is refused when
    the provider cannot be reached, and an unknown ``kid`` (key rotation)
    triggers one shared re-fetch, at most once per cooldown. Every HTTP call this
    class makes - discovery document, JWKS - goes through :func:`_pinned_get`,
    never PyJWT's own ``PyJWKClient`` (which fetches via ``urllib.request.urlopen``
    on a path the SSRF guard cannot see). The signing-key lookup runs in a worker
    thread so the event loop is never blocked; only the first fetch, a key
    rotation or a set past the ceiling make a caller wait for the provider.
    """

    def __init__(
        self,
        config: SecurityConfig | None = None,
        lifecycle: TokenLifecycleConfig | None = None,
        ledger: OIDCRevocationLedger | None = None,
    ) -> None:
        self._config = config or get_security_config()
        lifecycle = lifecycle or get_token_lifecycle_config()
        self._jwks_max_age = float(lifecycle.oidc_jwks_max_age_seconds)
        # A verified token is remembered for at most AUTH_REVOCATION_CACHE_SECONDS
        # (never past its exp, never after a failure, evicted by a local revoke).
        self._cache = VerifiedTokenCache(lifecycle.auth_revocation_cache_seconds)
        self._ledger = ledger or OIDCRevocationLedger()
        self._init_jwks_cache()
        self._resolved_jwks_uri: str | None = None
        self._config_error = self._insecure_configuration()
        if self._config_error and self._config.oidc_enabled:
            logger.error(
                "oidc_disabled_insecure_configuration: %s OIDC verification "
                "stays off until it is fixed.",
                self._config_error,
            )

    def _insecure_configuration(self) -> str | None:
        """Why the configured issuer/JWKS URL cannot be trusted, if it cannot."""
        c = self._config
        for url, name in (
            (c.oidc_issuer, "OIDC_ISSUER"),
            (c.oidc_jwks_url, "OIDC_JWKS_URL"),
        ):
            # ``isinstance``: a settings stand-in without these fields (or one
            # that returns placeholders) must not break building the verifier.
            if isinstance(url, str) and url:
                if reason := insecure_url_reason(url, name):
                    return reason
        return None

    @property
    def is_configured(self) -> bool:
        """Whether OIDC verification is enabled and minimally configured."""
        c = self._config
        return bool(
            c.oidc_enabled
            and c.oidc_issuer
            and c.oidc_audience
            and self._config_error is None
        )

    def _jwks_uri(self) -> str:
        """Resolve the JWKS endpoint (explicit override or OIDC discovery).

        Sync (called inside a worker thread). Result is cached for the lifetime
        of the verifier so discovery happens at most once.
        """
        if self._config.oidc_jwks_url:
            return self._config.oidc_jwks_url
        if self._resolved_jwks_uri is not None:
            return self._resolved_jwks_uri
        configured = self._config.oidc_issuer or ""
        issuer = configured.rstrip("/")
        _assert_issuer_safe(issuer)
        # Provider JWKS paths vary (Okta/Azure/Keycloak each differ), so read the
        # standard discovery document rather than guessing a suffix.
        resp = _pinned_get(f"{issuer}{_DISCOVERY_SUFFIX}", timeout=_DISCOVERY_TIMEOUT_S)
        resp.raise_for_status()
        document = resp.json()
        # OIDC Discovery §4.3: the document's issuer MUST equal the URL it was
        # retrieved for. Without the check, whatever answers at that URL (a
        # misrouted proxy, a compromised host) could declare itself another
        # issuer's metadata and point us at its own keys.
        if document.get("issuer") != configured:
            raise InvalidTokenError("OIDC discovery document names a different issuer")
        jwks_uri = str(document["jwks_uri"])
        if reason := insecure_url_reason(jwks_uri, "jwks_uri"):
            raise InvalidTokenError(reason)
        _assert_issuer_safe(jwks_uri)
        self._resolved_jwks_uri = jwks_uri
        return self._resolved_jwks_uri

    def _load_jwk_set(self) -> jwt.PyJWKSet:
        """Fetch and parse the JWKS document through the SSRF-pinned path."""
        resp = _pinned_get(self._jwks_uri(), timeout=_DISCOVERY_TIMEOUT_S)
        resp.raise_for_status()
        return jwt.PyJWKSet.from_dict(resp.json())

    def _decode(self, token: str, signing_key: Any) -> dict[str, Any]:
        """Verify signature and registered claims (PyJWT errors propagate)."""
        return jwt.decode(
            token,
            signing_key,
            algorithms=self._config.oidc_algorithms,
            audience=self._config.oidc_audience,
            issuer=self._config.oidc_issuer,
            options={"require": ["exp", "iss", "aud"]},
        )

    async def verify(self, token: str) -> AuthUser:
        """Verify an OIDC token and map its claims to an :class:`AuthUser`.

        Raises:
            InvalidTokenError: If OIDC is not configured, the signature/claims
                fail validation, the token is an ID token or has been revoked
                locally, or the signing key cannot be resolved.
        """
        if not self.is_configured:
            raise InvalidTokenError("OIDC verification is not configured")

        digest = credential_digest(token.encode())
        if (cached := self._cache.get(digest)) is not None:
            return cached
        began = self._cache.begin()

        try:
            signing_key = await asyncio.to_thread(self._resolve_signing_key, token)
        except Exception as e:
            # Network/JWKS errors must not leak token bytes into logs.
            logger.warning("oidc_jwks_resolution_failed: %s", type(e).__name__)
            raise InvalidTokenError("Unable to resolve OIDC signing key") from e

        try:
            payload = self._decode(token, signing_key)
        except jwt.ExpiredSignatureError as e:
            raise InvalidTokenError("OIDC token has expired") from e
        except jwt.InvalidTokenError as e:
            # Same rule as the local JWT path (baselith/core/auth/jwt.py): the reason
            # goes to the log, never into the message that becomes the 401
            # ``detail``. PyJWT's text names the failing check and would let a
            # caller enumerate the expected issuer/audience one probe at a time.
            logger.warning(
                "oidc_verification_failed",
                reason=type(e).__name__,
                detail=sanitize_log_value(str(e)),
            )
            raise InvalidTokenError("Invalid OIDC token") from e

        self._refuse_id_token(token, payload)
        await self._refuse_if_revoked(token, payload)
        user = self._build_user(payload)
        self._cache.put(digest, user, payload["exp"], began)
        return user

    def invalidate_cache(self) -> None:
        """Forget every remembered verification (a local revocation just ran).

        Called by :meth:`revoke_user` and by
        :meth:`AuthManager.revoke_user_tokens`, whose epoch bump ends federated
        sessions through the shared stamp, so no token verified before it is
        served from memory afterwards.
        """
        self._cache.clear()

    async def _refuse_if_revoked(self, token: str, payload: dict[str, Any]) -> None:
        """Consult the local deny-list and the per-user stamp (fail closed)."""
        try:
            reason = await self._ledger.is_revoked(
                issuer=str(payload["iss"]),
                jti=payload.get("jti"),
                uti=payload.get("uti"),
                token=token,
                user_id=self._identity(payload),
                issued_at=payload.get("iat"),
            )
        except RevocationStoreError as exc:
            logger.error("oidc_revocation_check_failed", error=str(exc))
            raise InvalidTokenError("Unable to verify OIDC token status") from exc
        if reason:
            logger.info("oidc_token_revoked_locally", reason=reason)
            raise InvalidTokenError("OIDC token has been revoked")

    async def revoke_token(self, token: str) -> bool:
        """Stop honouring one federated token until it expires.

        The token must verify first (signature, ``iss``, ``aud``): the deny-list
        is not a way for an unauthenticated caller to blacklist someone else's
        ``jti``. The provider is not told; this only ends the token *here*.

        Returns:
            ``True`` when the token is now refused (or already expired).
            ``False`` when it was not applied: not a valid token for this
            verifier, or the store was unreachable. The caller must not report
            the token as revoked.
        """
        if not self.is_configured:
            return False
        digest = credential_digest(token.encode())
        # Evicted before the write (a request now would otherwise be answered
        # from memory) and after it (a verification already in flight that read
        # the store before the entry existed must not store its verdict).
        self._cache.discard(digest)
        try:
            signing_key = await asyncio.to_thread(self._resolve_signing_key, token)
            payload = self._decode(token, signing_key)
        except Exception as exc:
            # The rule reads "token" in the event name as a secret being logged;
            # the only argument is the exception's class name, never the
            # presented credential.
            # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure
            logger.warning("oidc_revoke_token_rejected: %s", type(exc).__name__)
            return False
        ttl = int(payload["exp"]) - int(time.time())
        if ttl <= 0:
            return True
        try:
            await self._ledger.deny_token(
                issuer=str(payload["iss"]),
                jti=payload.get("jti"),
                uti=payload.get("uti"),
                token=token,
                ttl_seconds=ttl,
            )
        except RevocationStoreError as exc:
            logger.error("oidc_revoke_token_failed", error=str(exc))
            return False
        finally:
            self._cache.discard(digest)
        return True

    async def revoke_user(self, user_id: str) -> bool:
        """Refuse every federated token of ``user_id`` issued up to now.

        ``AuthManager.revoke_user_tokens`` already does this through the shared
        stamp; call this directly to end a federated user's sessions without
        touching a local epoch.

        Returns:
            ``False`` when the invalidation was not recorded (store down).
        """
        self._cache.clear()
        try:
            await self._ledger.revoke_user(user_id)
        except RevocationStoreError as exc:
            logger.error("oidc_revoke_user_failed", error=str(exc))
            return False
        finally:
            self._cache.clear()
        return True
