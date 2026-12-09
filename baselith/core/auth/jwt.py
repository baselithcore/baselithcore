"""
JWT token handling.
"""

import time
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any

import jwt
from pydantic import SecretStr

from baselith.core.auth._jwt_claims import _RESERVED_CLAIMS as _RESERVED_CLAIMS
from baselith.core.auth._jwt_claims import (
    _sanitize_extra_claims as _sanitize_extra_claims,
)
from baselith.core.auth._jwt_keys import FORBIDDEN_ALGORITHMS, JWTKeyRing
from baselith.core.auth._jwt_rotation import RefreshRotationMixin
from baselith.core.auth._token_epoch import (
    epoch_matches,
    parse_epoch,
    revoked_at_prefix,
)
from baselith.core.auth.types import (
    AuthRole,
    AuthUser,
    InvalidTokenError,
    TokenExpiredError,
)
from baselith.core.cache.redis_cache import create_redis_client
from baselith.core.config.cache import get_redis_cache_config
from baselith.core.config.token_lifecycle import (
    TokenLifecycleConfig,
    get_token_lifecycle_config,
)
from baselith.core.observability.logging import get_logger
from baselith.core.security.digest import credential_digest
from baselith.core.utils.logsafe import sanitize_log_value

logger = get_logger(__name__)

# Message returned for EVERY non-expiry verification failure. Deliberately
# uninformative: it can reach the client as the HTTP 401 ``detail``, and PyJWT's
# own text names which check failed ("Signature verification failed",
# "Audience doesn't match", …) — a free oracle telling a forger which field to
# fix next. The real reason is logged and kept on ``__cause__``.
_GENERIC_INVALID_TOKEN = "Invalid token"  # noqa: S105

# Signing algorithms that are never acceptable: "none" disables signature
# verification entirely (the classic JWT downgrade attack). Enforced by the key
# ring at construction; re-exported here for callers that referenced it.
_FORBIDDEN_ALGORITHMS = FORBIDDEN_ALGORITHMS

# The in-process verify cache holds a successful verification for at most
# ``AUTH_REVOCATION_CACHE_SECONDS`` (default 5, 0 disables; never past the
# token's own exp), so repeated authenticated requests skip the signature check
# and the Redis blacklist round-trip. That window is the revocation staleness
# bound: a token revoked on another worker may still be accepted for up to this
# long (a revoke on this worker evicts at once).

# Hard cap on the number of cached verifications. Entries expire after at most
# the TTL above but are only evicted lazily on access/revoke, so
# without a ceiling a flood of distinct valid tokens (rotation, token spray)
# could grow the dict unbounded between sweeps. When full, the oldest entry is
# evicted (LRU). 8192 ≈ a few hundred KB of AuthUser refs — generous for the
# 5-second window while still bounding worst-case memory.
_VERIFY_CACHE_MAX_ENTRIES = 8192


class JWTHandler(RefreshRotationMixin):
    """
    JWT token handler using industry-standard PyJWT library.

    Minting (``create_token`` / ``create_refresh_token``) lives in
    :class:`~baselith.core.auth._jwt_issue.TokenIssuanceMixin`; per-user epoch storage
    in :class:`~baselith.core.auth._token_epoch.TokenEpochMixin`; refresh-token
    rotation in :class:`~baselith.core.auth._jwt_rotation.RefreshRotationMixin`
    (which builds on both). What remains here is the verification side:
    decoding, revocation and the verify cache.
    """

    def __init__(
        self,
        secret_key: str | SecretStr,
        algorithm: str = "HS256",
        token_lifetime: int = 3600,  # 1 hour
        refresh_lifetime: int = 86400 * 7,  # 7 days
        issuer: str | None = None,
        audience: str | None = None,
        strict_validation: bool = False,
        keys: dict[str, str | SecretStr] | None = None,
        active_kid: str | None = None,
        signing_key: str | SecretStr | None = None,
        lifecycle: TokenLifecycleConfig | None = None,
    ) -> None:
        # Refresh-family lifetime and legacy-key acceptance come from the
        # deployment's token-lifecycle settings; ``AuthManager`` does not pass
        # them, so the handler reads them itself.
        lifecycle = lifecycle or get_token_lifecycle_config()
        # Accept SecretStr so callers can keep the key wrapped (no plaintext in
        # tracebacks/Sentry frames) and unwrap only here at the last moment.
        self._secret_key = (
            secret_key.get_secret_value()
            if isinstance(secret_key, SecretStr)
            else secret_key
        )
        # The key ring holds every key this process will accept and the one it
        # signs with. With no ``keys`` configured it degenerates to exactly the
        # previous behaviour: one secret, HS256, unlabelled tokens.
        self._keyring = JWTKeyRing(
            secret_key=secret_key,
            algorithm=algorithm,
            keys=keys,
            active_kid=active_kid,
            signing_key=signing_key,
            accept_legacy_secret_key=lifecycle.jwt_accept_legacy_secret_key,
        )
        self._algorithm = algorithm
        self._token_lifetime = token_lifetime
        self._refresh_lifetime = refresh_lifetime
        # Longest a refresh lineage may be rotated, counted from its login (0 =
        # unbounded). See baselith.core.auth._jwt_rotation.
        self._refresh_absolute_lifetime = lifecycle.refresh_absolute_lifetime_seconds
        self._issuer = issuer
        self._audience = audience
        # When True, verify_token rejects tokens missing aud/iss claims even if
        # not configured on the handler. Recommended for multi-region deployments
        # to prevent cross-cluster token acceptance. Opt-in via env JWT_STRICT_VALIDATION.
        self._strict_validation = strict_validation
        if strict_validation and not (issuer and audience):
            logger.warning(
                "jwt_strict_validation_enabled_without_iss_aud",
                extra={
                    "issuer_configured": bool(issuer),
                    "audience_configured": bool(audience),
                },
            )

        # Tiny TTL cache for successful verifications, keyed on a sha256 hash of
        # the raw token (never the token itself, to avoid storing credentials in
        # memory). Maps token-hash -> (AuthUser, expiry_monotonic).
        self._verify_cache: OrderedDict[str, tuple[AuthUser, float]] = OrderedDict()
        self._verify_cache_seconds = lifecycle.auth_revocation_cache_seconds

        config = get_redis_cache_config()
        self._redis = create_redis_client(config.url)
        self._blacklist_prefix = config.cache_prefix + ":jwt_blacklist:"
        # Revoked refresh-token FAMILIES (rotation lineages). Presenting an
        # already-rotated refresh token is indistinguishable from theft
        # (RFC 9700 §4.14.2), so the whole lineage is revoked — including the
        # thief's freshly rotated descendant.
        self._family_blacklist_prefix = config.cache_prefix + ":jwt_family_blacklist:"
        # Per-user token epoch (see baselith.core.auth._token_epoch): bumping it
        # invalidates every access token already minted for that user.
        self._epoch_prefix = config.cache_prefix + ":jwt_user_epoch:"
        # When each user's epoch last moved, for tokens that carry no epoch
        # (legacy refresh tokens, federated OIDC tokens).
        self._revoked_at_prefix = revoked_at_prefix(config.cache_prefix)

    def could_have_issued(self, token: str) -> bool:
        """Whether this handler's key ring could have signed ``token``.

        Reads the unverified header only. ``False`` means local verification
        would certainly fail (see :meth:`JWTKeyRing.could_have_issued`); it is
        used to route a federated bearer straight to the identity provider.
        """
        return self._keyring.could_have_issued(token)

    def forget_verified(self) -> None:
        """Drop every cached verification (a local sign-out-everywhere ran)."""
        self._verify_cache.clear()

    async def revoke_token(self, token: str) -> None:
        """
        Revoke a token by adding its jti to the Redis blacklist.

        Args:
            token: Encoded token string
        """
        # Drop any cached verification for this exact token so revocation is
        # immediate within this process (the short TTL bounds it across others).
        self._verify_cache.pop(credential_digest(token.encode()), None)

        try:
            # Decode without verifying expiration to revoke already-expired tokens gracefully
            payload = self._keyring.decode(token, options={"verify_exp": False})
        except jwt.InvalidTokenError:
            return  # Ignore completely invalid tokens

        jti = payload.get("jti")
        exp = payload.get("exp")

        if jti and exp:
            now = int(time.time())
            ttl = int(exp) - now
            # Security assumption: already-expired tokens (ttl <= 0) are NOT
            # added to the blacklist because verify_token always calls jwt.decode
            # with verify_exp=True (the default), which will raise ExpiredSignatureError
            # before the blacklist is even consulted. Skipping the setex avoids
            # storing entries with a zero/negative TTL that Redis would reject or
            # immediately evict anyway. If this assumption ever changes (e.g. a
            # code path that verifies tokens with verify_exp=False), this method
            # must be updated to also blacklist expired tokens.
            if ttl > 0:
                await self._redis.setex(self._blacklist_prefix + jti, ttl, b"1")

    @staticmethod
    def _enforce_token_type(user: AuthUser, expected_type: str | None) -> None:
        """Raise ``InvalidTokenError`` if the user's token type is not allowed."""
        if expected_type is None:
            return
        actual = user.metadata.get("type", "access") if user.metadata else "access"
        if actual != expected_type:
            raise InvalidTokenError(
                f"Token type {actual!r} is not valid here (expected {expected_type!r})"
            )

    async def verify_token(
        self, token: str, *, expected_type: str | None = "access"
    ) -> AuthUser:
        """
        Verify and decode a token.

        Args:
            token: Encoded token string
            expected_type: Required value of the token's ``type`` claim. Defaults
                to ``"access"`` so a long-lived **refresh** token cannot be
                presented as a bearer access token (access tokens carry no
                ``type`` claim → treated as ``"access"``). Pass ``"refresh"``
                when consuming a refresh token, or ``None`` to skip the check.

        Returns:
            AuthUser with decoded claims

        Raises:
            TokenExpiredError: If token expired
            InvalidTokenError: If token is invalid or of the wrong type. Its
                message is deliberately generic (``"Invalid token"``) because it
                reaches the client as the 401 ``detail``; the discriminating
                reason is logged (``jwt_verification_failed``) and preserved on
                ``__cause__``.

        Note:
            A successful verification is cached in-process for a short window
            (``AUTH_REVOCATION_CACHE_SECONDS``), keyed on a sha256 hash of the raw
            token. Cache hits skip both the signature check and the Redis
            blacklist lookup, so a revocation may take up to that window to take
            effect. The cache never extends past the token's own ``exp``.
        """
        # Cache key is a hash of the token, never the raw token itself, so we do
        # not retain credentials in process memory.
        cache_key = credential_digest(token.encode())
        now = time.monotonic()
        cached = self._verify_cache.get(cache_key)
        if cached is not None:
            user, expiry = cached
            if expiry > now:
                # Enforce the token-type gate on cache hits too — the cache is
                # keyed only on the token, so a refresh token cached during
                # rotation must not be replayable on the access path.
                self._enforce_token_type(user, expected_type)
                # Mark as most-recently-used so the LRU eviction keeps hot
                # tokens and sheds idle ones.
                self._verify_cache.move_to_end(cache_key)
                return user
            # Expired entry: drop it and fall through to a full verification.
            self._verify_cache.pop(cache_key, None)

        decode_options: dict[str, Any] = {}
        if self._audience:
            decode_options["audience"] = self._audience
        if self._issuer:
            decode_options["issuer"] = self._issuer

        try:
            payload = self._keyring.decode(
                token,
                # A token without `exp` would never expire and could not be
                # blacklisted by revoke_token (which needs exp for the TTL).
                options={"require": ["exp"]},
                **decode_options,
            )
        except jwt.ExpiredSignatureError as e:
            raise TokenExpiredError("Token has expired") from e
        except jwt.InvalidTokenError as e:
            # Logged HERE, not left to the caller: not every caller logs (e.g.
            # rotate_refresh_token only prints the wrapper's message), so this
            # is the one place that guarantees an operator can still tell a bad
            # signature from a wrong audience. The PyJWT text can embed caller
            # input (an unknown ``kid`` is echoed back), hence the sanitizer.
            # ``from e`` keeps the PyJWT subtype on ``__cause__``, so
            # AuthManager's audit line stays as precise as before.
            logger.warning(
                "jwt_verification_failed",
                reason=type(e).__name__,
                detail=sanitize_log_value(str(e)),
            )
            raise InvalidTokenError(_GENERIC_INVALID_TOKEN) from e

        if self._strict_validation:
            if not payload.get("aud"):
                raise InvalidTokenError("Token missing required 'aud' claim")
            if not payload.get("iss"):
                raise InvalidTokenError("Token missing required 'iss' claim")

        family = payload.get("family")
        is_refresh = payload.get("type") == "refresh"

        # The revocation checks are up to three independent Redis reads (jti
        # blacklist, family blacklist, user epoch). They are issued as ONE MGET:
        # a verify-cache miss pays a single round trip, and no task is spawned
        # per read (M2M clients that mint a token per request miss the cache
        # every time). A Redis failure fails the whole read and propagates, so
        # the token is refused; check order below is unchanged: blacklist
        # first, then family, then epoch.
        is_blacklisted, family_revoked, epoch_ok = await self._revocation_state(
            payload, is_refresh=is_refresh
        )

        if is_blacklisted:
            # A blacklisted REFRESH token being presented again means it was
            # already consumed by rotation — someone (victim or thief) holds
            # a stolen copy (RFC 9700 §4.14.2). Revoke the whole rotation
            # family so the thief's freshly minted descendant dies with it.
            if family and is_refresh:
                logger.warning(
                    "jwt_refresh_reuse_detected_family_revoked", family=family
                )
                await self._revoke_family(family)
            raise InvalidTokenError("Token has been revoked")
        if family_revoked:
            raise InvalidTokenError("Token family has been revoked")

        # Bulk invalidation: a password change / disable / sign-out-everywhere
        # bumps the user's epoch, stranding every token minted under the old one
        # without having to know their jtis. Checked after the blacklist so a
        # revoked token reports as revoked, not merely stale.
        if not epoch_ok:
            logger.info("jwt_rejected_stale_epoch", user=payload.get("sub"))
            raise InvalidTokenError("Token has been invalidated")

        # Build AuthUser
        roles = {AuthRole(r) for r in payload.get("roles", ["user"])}
        scopes = {str(s) for s in payload.get("scopes", [])}
        user = AuthUser(
            user_id=payload["sub"],
            roles=roles,
            scopes=scopes,
            token_id=payload.get("jti"),
            # Extract tenant_id from payload, default to "default" if not present
            tenant_id=payload.get("tenant_id", "default"),
            expires_at=datetime.fromtimestamp(payload["exp"], tz=UTC),
            metadata=payload,
        )

        # Reject a token whose type does not match the calling context (e.g. a
        # refresh token presented as an access bearer). Enforced before caching
        # so a wrong-type token is never stored as a valid verification.
        self._enforce_token_type(user, expected_type)

        # Cache the result, bounding the TTL to both the short max window and the
        # token's remaining lifetime so we never serve a verification past exp.
        remaining = float(payload["exp"]) - time.time()
        ttl = min(self._verify_cache_seconds, remaining)
        if ttl > 0:
            self._verify_cache[cache_key] = (user, now + ttl)
            self._verify_cache.move_to_end(cache_key)
            # Bound memory: evict the least-recently-used entries once the cache
            # exceeds its cap. Entries are short-lived anyway; this only matters
            # under a burst of distinct valid tokens within the TTL window.
            while len(self._verify_cache) > _VERIFY_CACHE_MAX_ENTRIES:
                self._verify_cache.popitem(last=False)

        return user

    async def _revocation_state(
        self, payload: dict[str, Any], *, is_refresh: bool
    ) -> tuple[Any, Any, bool]:
        """``(blacklisted, family_revoked, epoch_current)`` in one Redis read.

        Every key the verdict needs goes into a single ``MGET``. A token whose
        epoch cannot be judged from one counter read (no ``tv`` claim on a
        refresh token: it also needs the revoked-at stamp) keeps the dedicated
        path, :meth:`epoch_is_current`.

        Raises:
            Exception: Whatever the client raises. The blacklist is a security
                read: the caller refuses the token rather than guess.
        """
        jti = payload.get("jti")
        family = payload.get("family")
        user_id = payload.get("sub")
        claimed = payload.get("tv")
        keys: list[str] = []
        slot: dict[str, int] = {}
        if jti:
            slot["jti"] = len(keys)
            keys.append(self._blacklist_prefix + jti)
        if family and is_refresh:
            slot["family"] = len(keys)
            keys.append(self._family_blacklist_prefix + family)
        batched_epoch = bool(user_id) and claimed is not None
        if batched_epoch:
            slot["epoch"] = len(keys)
            keys.append(self._epoch_prefix + str(user_id))
        values = await self._redis.mget(keys) if keys else []
        if batched_epoch:
            epoch_ok = epoch_matches(
                claimed, parse_epoch(values[slot["epoch"]], str(user_id))
            )
        else:
            epoch_ok = await self.epoch_is_current(payload)
        return (
            values[slot["jti"]] if "jti" in slot else None,
            values[slot["family"]] if "family" in slot else None,
            epoch_ok,
        )
