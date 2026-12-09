"""
Centralized Identity and Access Management (IAM).

Provides a unified interface for authenticating requests via JWT or API
keys. Implements role-based access control (RBAC) through decorators,
ensuring the 'Sacred Core' remains protected from unauthorized access.
"""

from collections.abc import Callable
from typing import Any

from pydantic import SecretStr

from baselith.core.auth.api_keys import APIKeyValidator
from baselith.core.auth.jwt import JWTHandler
from baselith.core.auth.mfa import TOTPProvider
from baselith.core.auth.oidc import OIDCVerifier
from baselith.core.auth.types import (
    AuthRole,
    AuthUser,
    InsufficientPermissionsError,
    InsufficientScopeError,
    TokenExpiredError,
)
from baselith.core.config.security import SecurityConfig, get_security_config
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)


class AuthManager:
    """
    Manager for system-wide authentication and authorization.

    Coordinates between different authentication schemes (JWT, API Keys)
    and provides high-level utilities for identity verification and
    permission checking. Acts as the primary gatekeeper for protected
    resources within the framework.
    """

    def __init__(
        self,
        config: SecurityConfig | None = None,
        secret_key: str | None = None,
        token_lifetime: int | None = None,
    ) -> None:
        """
        Initialize AuthManager.

        Args:
            config: Security configuration (injected)
            secret_key: Optional secret key (legacy/overrides config)
            token_lifetime: Access-token lifetime in seconds. When ``None``
                (the default), it is read from
                ``SecurityConfig.access_token_lifetime`` (env
                ``AUTH_ACCESS_TOKEN_LIFETIME`` / ``AUTH_SESSION_LIFETIME``,
                default 3600) so operator config actually governs the issued
                token ``exp``. An explicit value overrides the config.
        """
        self._config = config or get_security_config()
        if token_lifetime is None:
            token_lifetime = int(getattr(self._config, "access_token_lifetime", 3600))

        # Determine secret key: explicit arg > config. Keep it wrapped in
        # SecretStr where possible so the plaintext is not unwrapped until it
        # reaches JWTHandler (avoids leaking via repr/tracebacks here).
        final_secret: str | SecretStr | None
        if secret_key:
            final_secret = secret_key
        elif self._config.secret_key:
            final_secret = self._config.secret_key
        else:
            final_secret = None
        if not final_secret:
            raise ValueError(
                "SECRET_KEY is not configured. "
                'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(64))"'
            )

        from baselith.core.auth._jwt_keys import parse_key_map

        self._jwt = JWTHandler(
            final_secret,
            algorithm=str(getattr(self._config, "jwt_algorithm", "HS256") or "HS256"),
            token_lifetime=token_lifetime,
            issuer=getattr(self._config, "jwt_issuer", None),
            audience=getattr(self._config, "jwt_audience", None),
            strict_validation=bool(
                getattr(self._config, "jwt_strict_validation", False)
            ),
            # An empty ring is the default and keeps single-secret behaviour;
            # populated, it lets the deployment rotate keys without logging
            # everyone out. See baselith.core.auth._jwt_keys.
            keys=parse_key_map(getattr(self._config, "jwt_keys", None)),  # type: ignore[arg-type]
            active_kid=getattr(self._config, "jwt_active_kid", None),
            signing_key=getattr(self._config, "jwt_signing_key", None),
        )
        self._api_keys = APIKeyValidator(config=self._config)
        # Federated SSO. Inert unless OIDC_ENABLED + issuer/audience are set.
        self._oidc = OIDCVerifier(config=self._config)
        # TOTP second factor (NIS2 Art. 21(2)(j)). Lazily built — only callers
        # that opt into MFA touch it; existing auth paths are unaffected.
        self._mfa: TOTPProvider | None = None

    @property
    def jwt(self) -> JWTHandler:
        """Get JWT handler."""
        return self._jwt

    @property
    def api_keys(self) -> APIKeyValidator:
        """Get API key validator."""
        return self._api_keys

    @property
    def oidc(self) -> OIDCVerifier:
        """Get the OIDC verifier (inert unless configured)."""
        return self._oidc

    @property
    def mfa(self) -> TOTPProvider:
        """Get the TOTP multi-factor provider, configured with the deployment issuer.

        Use to enroll a user (``mfa.enroll(account)``) and to verify a step-up
        code or recovery code at login. The provider is stateless; persisting
        the enrollment secret (encrypted) and recovery-code hashes is the
        application's responsibility. See ``MFA_ENABLED`` / ``MFA_ISSUER``.
        """
        if self._mfa is None:
            self._mfa = TOTPProvider(
                issuer=getattr(self._config, "mfa_issuer", "BaselithCore")
            )
        return self._mfa

    @property
    def mfa_enabled(self) -> bool:
        """Whether MFA is switched on for this deployment (``MFA_ENABLED``)."""
        return bool(getattr(self._config, "mfa_enabled", False))

    async def _verify_bearer(self, credential: str) -> AuthUser:
        """Verify a bearer token: local HS256 first, OIDC fallback if enabled.

        Returns an anonymous user if neither path accepts the token. Local
        verification is tried first so the common (self-issued) token path stays
        a single in-process check with no network dependency.
        """
        try:
            user = await self._jwt.verify_token(credential)
            # DEBUG (not INFO): this fires on every authenticated request, and
            # the security middleware already emits a per-request DEBUG audit
            # line. Lazy %-args so the string is never built when DEBUG is off.
            logger.debug(
                "AUDIT | AUTH | JWT Authentication successful for user %s",
                user.user_id,
            )
            return user
        except Exception as local_exc:
            if not self._oidc.is_configured:
                # Log only the exception class — messages may include token bytes.
                # An *expired* access token is routine (the client silently
                # refreshes and retries), so log it at DEBUG to keep it out of
                # the WARNING stream; malformed/bad-signature/revoked tokens stay
                # at WARNING as a genuine signal worth surfacing.
                log = (
                    logger.debug
                    if isinstance(local_exc, TokenExpiredError)
                    else logger.warning
                )
                # ``verify_token`` collapses every non-expiry failure into the
                # base ``InvalidTokenError``, so the class name alone is opaque.
                # Surface the discriminating detail: the underlying PyJWT cause
                # *class* (InvalidSignatureError / DecodeError /
                # InvalidAudienceError / MissingRequiredClaimError …) when the
                # error was wrapped, else our own message (token-type mismatch /
                # missing claim). Neither includes token bytes — only the raw
                # message does, which we still never log. The bound request
                # context already carries http_path/http_method, so the
                # offending route is visible on the same line.
                cause = local_exc.__cause__
                detail = type(cause).__name__ if cause is not None else str(local_exc)
                log(
                    "AUDIT | AUTH | JWT Authentication failed: %s (%s)",
                    type(local_exc).__name__,
                    detail,
                )
                return AuthUser(user_id="anonymous", roles={AuthRole.ANONYMOUS})

        # Local verification failed and OIDC is configured — try the IdP.
        try:
            user = await self._oidc.verify(credential)
            logger.info(
                f"AUDIT | AUTH | OIDC Authentication successful for user {user.user_id}"
            )
            return user
        except Exception as oidc_exc:
            logger.warning(
                "AUDIT | AUTH | Bearer Authentication failed (local+OIDC): %s",
                type(oidc_exc).__name__,
            )
            return AuthUser(user_id="anonymous", roles={AuthRole.ANONYMOUS})

    async def revoke_user_tokens(self, user_id: str) -> bool:
        """Invalidate every access token currently held for ``user_id``.

        The blunt instrument for the cases where the tokens cannot be
        enumerated: password change after a compromise, account disable,
        "sign out everywhere". The bump covers access tokens, refresh tokens
        stamped with the epoch (mint them with ``manager.jwt.issue_refresh_token``)
        and federated OIDC tokens issued before it.

        Returns:
            ``True`` when the invalidation was recorded. ``False`` means it was
            NOT applied (the epoch store was unreachable) and the caller must
            not report the sessions as ended.
        """
        from baselith.core.auth._token_epoch import NO_EPOCH

        return await self._jwt.bump_user_epoch(user_id) != NO_EPOCH

    async def create_token(
        self,
        user_id: str,
        roles: set[AuthRole] | None = None,
        scopes: set[str] | None = None,
        lifetime: int | None = None,
        tenant_id: str | None = None,
        act: dict[str, Any] | None = None,
        **extra_claims: Any,
    ) -> str:
        """
        Issue a new JWT access token for a user.

        Args:
            user_id: Unique identifier for the user.
            roles: Set of permissions/roles to embed in the token.
            scopes: Explicit capability scopes to embed (``resource:action``).
            lifetime: Per-token access lifetime in seconds. Overrides the
                handler default. Use this for bounded-TTL tokens (e.g.
                impersonation) — passing ``exp`` via ``extra_claims`` is a no-op
                because ``exp`` is a stripped reserved claim.
            tenant_id: Tenant the token asserts. First-class because ``tenant_id``
                is a reserved claim — passing it via ``extra_claims`` is dropped.
            act: RFC 8693 actor claim (delegation/impersonation). First-class
                because ``act`` is reserved — via ``extra_claims`` it is dropped.
            **extra_claims: Any additional metadata to include in the payload.

        Returns:
            str: Encoded JWT string.
        """
        # Stamp the user's current token epoch so a later ``revoke_user_tokens``
        # can strand this token without knowing its jti. Resolved here because
        # reading it is async and ``JWTHandler.create_token`` is not.
        token = self._jwt.create_token(
            user_id,
            roles,
            extra_claims,
            scopes=scopes,
            lifetime=lifetime,
            token_epoch=await self._jwt.current_user_epoch(user_id),
            tenant_id=tenant_id,
            act=act,
        )
        logger.info(
            f"AUDIT | AUTH | Token issued for user {user_id} with roles "
            f"{[r.value for r in (roles or [])]} scopes {sorted(scopes or [])}"
        )
        return token

    @staticmethod
    def enforce_scopes(
        user: AuthUser | None,
        *required: str,
        require_all: bool = True,
    ) -> None:
        """Raise unless ``user`` is authenticated and holds the required scopes.

        Use at any choke point (route handler, tool gate, service call) to
        enforce least-privilege capability checks independent of HTTP routing.

        Args:
            user: The authenticated identity (``None`` → unauthenticated).
            *required: Scopes demanded (``resource:action``).
            require_all: When ``True`` every scope must be held; otherwise any.

        Raises:
            InsufficientScopeError: If unauthenticated or missing capability.
        """
        if not user or not user.is_authenticated:
            raise InsufficientScopeError(
                "Authentication required", required=set(required)
            )
        if required and not user.has_scopes(*required, require_all=require_all):
            raise InsufficientScopeError(
                f"Requires scope(s): {sorted(required)}", required=set(required)
            )

    def require_scopes(self, *required: str, require_all: bool = True) -> Callable:
        """
        Decorator enforcing capability scopes on a route/handler.

        The wrapped function must receive the identity as a ``user`` or
        ``current_user`` keyword argument (same convention as
        :meth:`require_auth`).

        Example:
            @auth.require_scopes("webhooks:write")
            async def create_webhook(user: AuthUser):
                ...
        """

        def decorator(func: Callable) -> Callable:
            import functools
            import inspect

            if inspect.iscoroutinefunction(func):

                @functools.wraps(func)
                async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                    user = kwargs.get("user") or kwargs.get("current_user")
                    self.enforce_scopes(user, *required, require_all=require_all)
                    return await func(*args, **kwargs)

                return async_wrapper

            @functools.wraps(func)
            def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
                user = kwargs.get("user") or kwargs.get("current_user")
                self.enforce_scopes(user, *required, require_all=require_all)
                return func(*args, **kwargs)

            return sync_wrapper

        return decorator

    async def rotate_refresh_token(self, refresh_token: str) -> tuple[str, str]:
        """
        Rotate a refresh token.

        Args:
            refresh_token: Raw JWT refresh token string

        Returns:
            Tuple of (new_access_token, new_refresh_token)
        """
        try:
            tokens = await self._jwt.rotate_refresh_token(refresh_token)
            logger.info("AUDIT | AUTH | Refresh token rotated successfully")
            return tokens
        except Exception as e:
            logger.warning(f"AUDIT | AUTH | Refresh token rotation failed: {e}")
            raise

    async def authenticate(self, auth_header: str | None) -> AuthUser:
        """
        Authenticate a user based on the provided Authorization header.

        Parsing logic handles both standard OIDC Bearer tokens and
        framework-specific API Keys.

        Args:
            auth_header: Raw 'Authorization' header string (e.g., 'Bearer <jwt>').

        Returns:
            AuthUser: A validated identity object. If authentication fails,
                     returns an anonymous user with limited permissions.
        """
        if not auth_header:
            return AuthUser(user_id="anonymous", roles={AuthRole.ANONYMOUS})

        parts = auth_header.split(" ", 1)
        if len(parts) != 2:
            return AuthUser(user_id="anonymous", roles={AuthRole.ANONYMOUS})

        scheme, credential = parts

        if scheme.lower() == "bearer":
            return await self._verify_bearer(credential)

        elif scheme.lower() == "apikey":
            # Honor the API_KEY_ENABLED switch: when disabled, do not accept API
            # keys at all (previously the flag was declared but never checked, so
            # keys stayed active even when an operator turned them "off").
            if not getattr(self._config, "api_key_enabled", True):
                logger.warning(
                    "AUDIT | AUTH | API key rejected: API_KEY_ENABLED is false"
                )
                return AuthUser(user_id="anonymous", roles={AuthRole.ANONYMOUS})
            auth_user = await self._api_keys.validate_key(credential)
            if auth_user:
                # DEBUG (not INFO): per-request success is already covered by the
                # middleware's audit line; lazy %-args avoid eager formatting.
                # The message deliberately avoids the word "key": only the
                # resolved user_id is logged and `credential` never reaches the
                # logger, but a literal secret-ish word next to an interpolated
                # argument trips the credential-disclosure scanners.
                logger.debug(
                    "AUDIT | AUTH | API authentication successful for user %s",
                    auth_user.user_id,
                )
                return auth_user
            else:
                logger.warning(
                    "AUDIT | AUTH | API Key Authentication failed: Invalid key"
                )
                return AuthUser(user_id="anonymous", roles={AuthRole.ANONYMOUS})

        # Never echo the raw scheme: a client that puts its token in the first
        # header field would have it logged verbatim. Only a plausible scheme
        # name (short, alphabetic) is printed; anything else is elided.
        printable_scheme = (
            scheme if scheme.isalpha() and len(scheme) <= 16 else "<invalid>"
        )
        logger.warning(
            "AUDIT | AUTH | Authentication failed: unsupported scheme %s",
            printable_scheme,
        )
        return AuthUser(user_id="anonymous", roles={AuthRole.ANONYMOUS})

    async def revoke_token(self, token: str) -> None:
        """
        Revoke an access token.

        Args:
            token: Raw JWT token string
        """
        await self._jwt.revoke_token(token)
        if self._oidc.is_configured:
            await self._oidc.revoke_token(token)
        logger.info("AUDIT | AUTH | Token revoked")

    def require_auth(self, roles: set[AuthRole] | None = None) -> Callable:
        """
        Decorator to require authentication.

        Args:
            roles: Required roles (any of these)

        Example:
            @auth.require_auth({AuthRole.ADMIN})
            async def admin_only_route(user: AuthUser):
                ...
        """

        def decorator(func: Callable) -> Callable:
            # We assume the decorated function is async or sync?
            import functools
            import inspect

            # Common logic for permission checking
            def _check_permissions(
                user_obj: AuthUser | None, required_roles: set[AuthRole] | None
            ) -> None:
                if not user_obj or not user_obj.is_authenticated:
                    raise InsufficientPermissionsError("Authentication required")
                if required_roles and not any(
                    user_obj.has_role(r) for r in required_roles
                ):
                    raise InsufficientPermissionsError(
                        f"Requires one of roles: {[r.value for r in required_roles]}"
                    )

            if inspect.iscoroutinefunction(func):

                @functools.wraps(func)
                async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                    user = kwargs.get("user") or kwargs.get("current_user")
                    _check_permissions(user, roles)
                    return await func(*args, **kwargs)

                return async_wrapper
            else:

                @functools.wraps(func)
                def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
                    user = kwargs.get("user") or kwargs.get("current_user")
                    _check_permissions(user, roles)
                    return func(*args, **kwargs)

                return sync_wrapper

        return decorator


# Global instance
_auth_manager: AuthManager | None = None


def get_auth_manager() -> AuthManager:
    """Get or create global auth manager."""
    global _auth_manager
    if _auth_manager is None:
        _auth_manager = AuthManager()
    return _auth_manager
