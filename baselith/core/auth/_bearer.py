"""Bearer-token routing for :class:`~baselith.core.auth.manager.AuthManager`.

A bearer is judged by the local JWT verifier first (a single in-process check
with no network dependency) and, when OIDC is configured, by the identity
provider second. The one shortcut: a token whose own *unverified* header says
the local key ring cannot have signed it (a different ``alg``, or a ``kid`` the
ring does not hold) skips the local attempt. That attempt could only fail, and
it costs a header parse, a doomed signature check and a WARNING per request.
The decision about the token is still made by the provider's signature check;
nothing is accepted on the strength of a header.
"""

from __future__ import annotations

from baselith.core.auth.jwt import JWTHandler
from baselith.core.auth.oidc import OIDCVerifier
from baselith.core.auth.types import AuthRole, AuthUser, TokenExpiredError
from baselith.core.observability.logging import get_logger

# The messages were always the manager's: keep their logger name.
logger = get_logger("baselith.core.auth.manager")


def _anonymous() -> AuthUser:
    return AuthUser(user_id="anonymous", roles={AuthRole.ANONYMOUS})


async def verify_bearer(
    jwt_handler: JWTHandler, oidc: OIDCVerifier, credential: str
) -> AuthUser:
    """Verify a bearer token: local JWT first, OIDC fallback if enabled.

    Returns an anonymous user if neither path accepts the token. Local
    verification is tried first so the common (self-issued) token path stays
    a single in-process check with no network dependency.
    """
    federated = oidc.is_configured
    if not federated or jwt_handler.could_have_issued(credential):
        try:
            user = await jwt_handler.verify_token(credential)
            # DEBUG (not INFO): this fires on every authenticated request, and
            # the security middleware already emits a per-request DEBUG audit
            # line. Lazy %-args so the string is never built when DEBUG is off.
            logger.debug(
                "AUDIT | AUTH | JWT Authentication successful for user %s",
                user.user_id,
            )
            return user
        except Exception as local_exc:
            if not federated:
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
                return _anonymous()

    # Local verification failed (or could not apply) and OIDC is configured —
    # try the IdP.
    try:
        user = await oidc.verify(credential)
        # DEBUG, like the local path: this is one line per federated request.
        logger.debug(
            "AUDIT | AUTH | OIDC Authentication successful for user %s", user.user_id
        )
        return user
    except Exception as oidc_exc:
        logger.warning(
            "AUDIT | AUTH | Bearer Authentication failed (local+OIDC): %s",
            type(oidc_exc).__name__,
        )
        return _anonymous()


__all__ = ["verify_bearer"]
