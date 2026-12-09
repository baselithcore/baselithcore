"""Per-user token epochs: invalidating access tokens already in circulation.

Revoking a JWT normally means blacklisting its ``jti``, which works when you
hold the token. The cases that matter most are the ones where you do not:
disabling an account, changing a password after a compromise, "sign out
everywhere". Those revoke the *refresh* token, but every access token already
minted stays valid until it expires — up to ``AUTH_SESSION_LIFETIME``. A short
TTL bounds that window; it does not close it.

An epoch closes it. Each user has a counter; every token records the value it
was minted under, and verification rejects any token whose value no longer
matches. Bumping the counter therefore invalidates that user's entire token
population at once, without enumerating a single token.

The counter lives in Redis rather than the database because it is read on the
verification path: a database round-trip per request would be both slow and a
new hard dependency for a code path that must keep working. The trade-off is
explicit — a Redis flush resets counters to zero, at which point tokens minted
under a higher epoch stop matching and are rejected. That fails *closed*
(everyone signs in again), which is the right direction for a security control.
"""

from __future__ import annotations

import time
from typing import Any

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

# Tokens minted before epochs existed carry no ``tv`` claim. ACCESS tokens
# without one are accepted unchanged: retrofitting a rejection would sign out
# every active user on deploy, and their own expiry closes the gap within one
# access-token lifetime. REFRESH tokens live for days, so they get a stricter
# rule (see :meth:`TokenEpochMixin.untagged_refresh_allowed`): accepted only
# while the user's epoch has never moved past the initial value, or when they
# were minted after the last bump.
NO_EPOCH = 0


def revoked_at_prefix(cache_prefix: str) -> str:
    """Key prefix under which each user's last epoch-bump time is stored.

    The counter says *that* a user's tokens were invalidated; this stamp says
    *when*, which is what a token that carries no epoch (a legacy refresh token,
    a federated OIDC token) can be compared against: ``iat`` at or before the
    stamp means the token predates the invalidation. Shared with
    :mod:`baselith.core.auth.oidc` so ``revoke_user_tokens`` ends federated
    sessions through the very same write. The key is this prefix plus the user
    id.
    """
    return f"{cache_prefix}:jwt_user_revoked_at:"


def parse_revoked_at(raw: Any) -> int | None:
    """A stored stamp as unix seconds, or ``None`` when there is none.

    An unreadable stamp reads as "revoked just now", never as "never revoked".
    """
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        logger.warning("token_revoked_at_unreadable")
        return 2**62


async def read_revoked_at(redis: Any, key: str) -> int | None:
    """The stamp stored at ``key`` as unix seconds, or ``None`` when absent.

    Raises:
        Exception: Whatever the client raises. Callers choose their fail mode:
            the local JWT path refuses the token, the federated path fails
            closed.
    """
    return parse_revoked_at(await redis.get(key))


def parse_epoch(raw: Any, user_id: str) -> int:
    """A stored epoch counter, :data:`NO_EPOCH` when absent or unreadable."""
    if raw is None:
        return NO_EPOCH
    try:
        return int(raw)
    except (TypeError, ValueError):
        logger.warning("token_epoch_unreadable", user_id=user_id)
        return NO_EPOCH


def epoch_matches(claimed: Any, current: int) -> bool:
    """Whether a token's ``tv`` claim equals the user's current epoch."""
    try:
        return int(claimed) == current
    except (TypeError, ValueError):
        return False


async def write_revoked_at(redis: Any, key: str) -> None:
    """Record "now" at ``key``: every token minted up to here is invalidated.

    No expiry on purpose, like the epoch counter itself: a stamp that lapsed
    would silently re-admit a token that is still inside its own lifetime.

    Raises:
        Exception: Whatever the client raises.
    """
    await redis.set(key, str(int(time.time())))


class TokenEpochMixin:
    """Redis-backed epoch storage, mixed into :class:`~baselith.core.auth.jwt.JWTHandler`.

    Expects the host class to provide ``_redis`` and ``_epoch_prefix``.
    """

    _redis: Any
    _epoch_prefix: str
    _revoked_at_prefix: str

    async def current_user_epoch(self, user_id: str) -> int:
        """The epoch a token minted for ``user_id`` right now would carry.

        Degrades to :data:`NO_EPOCH` when Redis is unreachable. That is
        deliberate on the *minting* side: refusing to issue tokens because a
        cache is down would turn a degraded dependency into a full outage,
        and the token simply ends up unprotected by this particular control
        rather than unprotected outright.
        """
        try:
            raw = await self._redis.get(self._epoch_prefix + user_id)
        except Exception as exc:  # never block token issuance
            logger.warning("token_epoch_read_failed", user_id=user_id, error=str(exc))
            return NO_EPOCH
        return parse_epoch(raw, user_id)

    async def bump_user_epoch(self, user_id: str) -> int:
        """Invalidate every access token currently held for ``user_id``.

        Call on any event that should end a user's sessions regardless of who
        is holding the tokens: password change, account disable/suspend, "sign
        out everywhere", administrative deprovisioning.

        Returns:
            The new epoch, or :data:`NO_EPOCH` if the counter or the bump
            timestamp could not be written — the caller should treat that as
            "the tokens are still live" and say so, because reporting a
            successful sign-out that did not happen is worse than reporting the
            failure.
        """
        try:
            new_epoch = await self._redis.incr(self._epoch_prefix + user_id)
        except Exception as exc:  # caller decides how to report the failure
            logger.error("token_epoch_bump_failed", user_id=user_id, error=str(exc))
            return NO_EPOCH
        try:
            # When, for tokens that carry no epoch of their own (legacy refresh
            # tokens, federated OIDC tokens): they are judged by ``iat``
            # against this stamp.
            await write_revoked_at(self._redis, self._revoked_at_prefix + user_id)
        except Exception as exc:
            # The counter already moved, so tokens that carry an epoch are
            # dead, but the ones judged by this stamp are not. Reporting
            # success would tell the caller the sessions ended when some did
            # not; a retry bumps again and rewrites the stamp.
            logger.error(
                "token_revoked_at_write_failed", user_id=user_id, error=str(exc)
            )
            return NO_EPOCH
        logger.info("token_epoch_bumped", user_id=user_id, epoch=int(new_epoch))
        return int(new_epoch)

    async def epoch_is_current(self, payload: dict[str, Any]) -> bool:
        """Whether ``payload``'s epoch still matches the user's current one.

        An access token with no ``tv`` claim is accepted (see :data:`NO_EPOCH`);
        a refresh token without one follows
        :meth:`untagged_refresh_allowed`. Any mismatch on a token that does
        carry ``tv`` — higher or lower — is a rejection: a token from a
        *higher* epoch than the store knows about means the store lost state,
        and honouring it would resurrect exactly the sessions a bump was meant
        to end.
        """
        user_id = payload.get("sub")
        if not user_id:
            return True
        claimed = payload.get("tv")
        if claimed is None:
            if payload.get("type") != "refresh":
                return True
            return await self.untagged_refresh_allowed(payload)
        return epoch_matches(claimed, await self.current_user_epoch(str(user_id)))

    async def untagged_refresh_allowed(
        self, payload: dict[str, Any], current: int | None = None
    ) -> bool:
        """Whether a refresh token carrying no ``tv`` may still be used.

        Refresh tokens minted before they carried an epoch (or by a caller that
        does not stamp one) escaped every "sign out everywhere": the bump never
        reached them and each rotation re-minted a token that was immune to the
        next bump too. They degrade safely instead of being cut off on deploy:

        * the user's epoch is still the initial value (never bumped): accepted
          until natural expiry, exactly as before;
        * the epoch has moved: accepted only if the token was minted *after*
          the last bump (``iat`` later than the recorded stamp), which a token
          that predates the bump cannot be. No stamp on record means the bump
          cannot be dated, so the token is refused.

        Args:
            payload: The verified token claims.
            current: The user's epoch if the caller already read it. Rotation
                passes the value it is about to stamp on the new tokens, so the
                decision and the stamp cannot straddle a concurrent bump.
        """
        user_id = payload.get("sub")
        if not user_id:
            return True
        if current is None:
            current = await self.current_user_epoch(str(user_id))
        if current == NO_EPOCH:
            return True
        iat = payload.get("iat")
        if not isinstance(iat, (int, float)):
            return False
        try:
            stamp = await read_revoked_at(
                self._redis, self._revoked_at_prefix + str(user_id)
            )
        except Exception as exc:
            logger.warning(
                "token_revoked_at_read_failed", user_id=str(user_id), error=str(exc)
            )
            return False
        return stamp is not None and int(iat) > stamp


__all__ = [
    "NO_EPOCH",
    "TokenEpochMixin",
    "epoch_matches",
    "parse_epoch",
    "parse_revoked_at",
    "read_revoked_at",
    "revoked_at_prefix",
    "write_revoked_at",
]
