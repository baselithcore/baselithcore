"""Refresh-token rotation: one use, one lineage, one bounded lifetime.

Split out of ``baselith.core.auth.jwt`` (file-size cap). Rotation is the one place
a long-lived credential is exchanged for fresh ones, so it carries the three
properties a refresh token has to have to be worth issuing:

* **Single use, atomically.** The presented token's ``jti`` is consumed with a
  set-if-absent write. Checking the blacklist and *then* writing to it left a
  window in which two concurrent rotations of one token both succeeded - the
  thief and the victim each walked away with a valid descendant and reuse
  detection never fired. The loser of the race is, by definition, a replay, so
  it revokes the whole lineage exactly like a late reuse does.
* **Bound to the user's epoch.** Both new tokens carry the epoch that was read
  *in this call* and that the presented token was checked against, so a "sign
  out everywhere" that lands during rotation strands the new tokens instead of
  being escaped by them.
* **A lineage has an end.** Each rotation grants a fresh refresh lifetime, so a
  stolen token that is used before it expires never dies. The lineage records
  when its login happened (``family_iat``) and refuses rotation past
  ``JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS``.

Roles are *carried* across rotation, not re-read. The framework does not own a
user store (see :mod:`baselith.core.auth.mfa`), so there is nothing here to ask
whether a role was since withdrawn; a role change is applied by revoking the
user's tokens (``revoke_user_tokens``), which makes the next rotation fail and
sends the user back through a login that does consult the store. Explicit
``scopes`` are not carried either way: the refresh token has no field for them
and the rotated access token derives its scopes from its roles.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from baselith.core.auth._jwt_issue import TokenIssuanceMixin
from baselith.core.auth._token_epoch import TokenEpochMixin
from baselith.core.auth.types import (
    AuthRole,
    AuthUser,
    InvalidTokenError,
    TokenExpiredError,
)
from baselith.core.observability.logging import get_logger
from baselith.core.security.digest import credential_digest

logger = get_logger(__name__)


class RefreshRotationMixin(TokenIssuanceMixin, TokenEpochMixin):
    """Refresh-token issuance and rotation, mixed into ``JWTHandler``.

    Builds on the minting and epoch mixins and expects the host class to
    provide ``verify_token`` and the Redis-backed state named below.
    """

    _redis: Any
    _blacklist_prefix: str
    _family_blacklist_prefix: str
    _verify_cache: Any

    if TYPE_CHECKING:

        async def verify_token(
            self, token: str, *, expected_type: str | None = "access"
        ) -> AuthUser: ...

    async def _revoke_family(self, family: str) -> None:
        """Revoke a whole rotation lineage (best effort, never raises).

        Presenting an already-rotated refresh token is indistinguishable from
        theft (RFC 9700 §4.14.2), so the lineage dies with it, including the
        thief's freshly rotated descendant. TTL = refresh lifetime: no
        descendant can outlive that window.
        """
        try:
            await self._redis.setex(
                self._family_blacklist_prefix + family,
                self._refresh_lifetime,
                b"1",
            )
        except Exception:  # pragma: no cover - detection best-effort
            logger.error("jwt_family_revocation_failed", family=family)

    async def issue_refresh_token(
        self,
        user_id: str,
        roles: set[AuthRole] | None = None,
        tenant_id: str | None = None,
        extra_claims: dict[str, Any] | None = None,
    ) -> str:
        """Create a refresh token stamped with the user's current epoch.

        The async counterpart of ``create_refresh_token``: reading the epoch is
        a Redis round trip, so it cannot live in the synchronous minter. Use it
        for every login, so the token is covered by "sign out everywhere" from
        its first use rather than only from its first rotation.
        """
        return self.create_refresh_token(
            user_id,
            roles=roles,
            tenant_id=tenant_id,
            extra_claims=extra_claims,
            token_epoch=await self.current_user_epoch(user_id),
        )

    async def rotate_refresh_token(self, refresh_token: str) -> tuple[str, str]:
        """Consume a refresh token and return a new ``(access, refresh)`` pair.

        Raises:
            InvalidTokenError: The token is invalid, not a refresh token,
                already used (the whole lineage is then revoked), or issued
                before the user's last "sign out everywhere".
            TokenExpiredError: The token expired, or its lineage reached the
                absolute lifetime.
        """
        cache_key = credential_digest(refresh_token.encode())
        # Rotation must never be answered from the short verify cache: a cache
        # hit skips the blacklist and epoch reads, which is exactly the window
        # a revoked token would slip through.
        self._verify_cache.pop(cache_key, None)
        user = await self.verify_token(refresh_token, expected_type="refresh")
        self._verify_cache.pop(cache_key, None)

        claims = user.metadata
        jti = claims.get("jti")
        family = claims.get("family")
        if not jti:
            # No jti means no way to make the token single-use.
            raise InvalidTokenError("Token cannot be rotated")
        now = int(time.time())
        started_at = int(claims.get("family_iat") or claims.get("iat") or now)

        absolute = self._refresh_absolute_lifetime
        if absolute > 0 and now >= started_at + absolute:
            logger.info("jwt_refresh_family_lifetime_exceeded", family=family)
            raise TokenExpiredError("Refresh token has reached its maximum lifetime")

        # The epoch the new tokens will carry, and the one the presented token
        # is judged against: the same read, so the two cannot straddle a bump.
        current = await self.current_user_epoch(user.user_id)
        if not await self._token_matches_epoch(claims, current):
            logger.info("jwt_rejected_stale_epoch", user=user.user_id)
            raise InvalidTokenError("Token has been invalidated")

        # Atomic consume. ``set ... NX`` answers None when the jti is already
        # taken: someone consumed this very token between our verification and
        # now - a concurrent rotation or a replay. Both are reuse.
        ttl = max(1, int(claims["exp"]) - now)
        consumed = await self._redis.set(
            self._blacklist_prefix + jti, b"1", nx=True, ex=ttl
        )
        if not consumed:
            logger.warning("jwt_refresh_reuse_detected_family_revoked", family=family)
            if family:
                await self._revoke_family(family)
            raise InvalidTokenError("Token has been revoked")

        tenant_id = claims.get("tenant_id")
        new_access = self.create_token(
            user.user_id, user.roles, tenant_id=tenant_id, token_epoch=current
        )
        new_refresh = self.create_refresh_token(
            user.user_id,
            roles=user.roles,
            tenant_id=tenant_id,
            # Preserve the lineage: descendants stay revocable as one family,
            # and the absolute lifetime keeps running from the original login.
            family=family,
            token_epoch=current,
            family_started_at=started_at,
        )
        return new_access, new_refresh

    async def _token_matches_epoch(self, claims: dict[str, Any], current: int) -> bool:
        """Judge a refresh token against an epoch the caller already read."""
        claimed = claims.get("tv")
        if claimed is None:
            return await self.untagged_refresh_allowed(claims, current)
        try:
            return int(claimed) == current
        except (TypeError, ValueError):
            return False


__all__ = ["RefreshRotationMixin"]
