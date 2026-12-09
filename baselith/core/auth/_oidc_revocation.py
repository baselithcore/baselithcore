"""Local revocation for federated (OIDC) tokens.

The identity provider owns these tokens, so the provider is the only party that
can *really* end them - but it cannot be asked on every request, and "sign out
everywhere", an account disable or a leaked access token must take effect here
now, not when the token expires. The local JWT path answers that with a ``jti``
deny-list and a per-user epoch; this module gives federated tokens the same two
levers over the same storage and the same keys:

* **Per token.** Denying a token stores an identifier of that token under the
  issuer's namespace until the token's own ``exp`` - after that it cannot
  verify anyway. The identifier is one the holder cannot change without
  invalidating the signature: the provider's ``jti``, else Entra's ``uti``,
  else a digest of the signed header and payload (:func:`_signed_part`). It is
  never derived from the signature segment or from the token *string*: the
  holder can rewrite that segment (non-canonical base64url trailing bits,
  padding, junk characters base64 decoding skips, ECDSA's ``(r, n-s)`` twin)
  and the token still verifies, so such a key would let a revoked token back in
  with one edited character.
* **Per user.** A federated token carries no epoch of ours, so it is judged by
  *time*: ``revoke_user_tokens`` records when it ran
  (:func:`~baselith.core.auth._token_epoch.write_revoked_at`) and any token whose
  ``iat`` is at or before that moment is refused. The stamp is the very key the
  local epoch bump writes, so ``AuthManager.revoke_user_tokens(user_id)`` ends a
  federated user's sessions without a second call. It is keyed on the identity
  claim's value; one verifier trusts exactly one issuer, so the issuer adds
  nothing to that key (deployments are separated by the cache prefix).

Fail mode: a deny-list that cannot be read is not an empty one. An unreachable
Redis refuses the token, as the local blacklist does.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from baselith.core.auth._token_epoch import (
    parse_revoked_at,
    revoked_at_prefix,
    write_revoked_at,
)
from baselith.core.cache.redis_cache import create_redis_client
from baselith.core.config.cache import get_redis_cache_config
from baselith.core.config.storage import get_storage_config
from baselith.core.observability.logging import get_logger
from baselith.core.security.digest import credential_digest
from baselith.core.utils.runtime_env import is_production_env

logger = get_logger(__name__)

#: Ceiling of the process-local fallback store (used only when no Redis client
#: can be built at all). Reaching it refuses new revocations instead of
#: forgetting old ones: an evicted deny entry would silently re-admit a token.
_MEMORY_MAX_ENTRIES = 100_000


def _signed_part(token: str) -> str:
    """The part of a compact JWS the signature covers: ``header.payload``.

    Everything before the last ``.``, exactly the bytes PyJWT verifies. Unlike
    the signature segment, the holder cannot alter any of it and still present
    a token that verifies. A string that is not a JWS at all (no ``.``) is
    returned whole: it can never have verified, so nothing is lost.
    """
    signed, dot, _signature = token.rpartition(".")
    return signed if dot else token


class RevocationStoreError(RuntimeError):
    """The revocation store could not be read or written."""


class _MemoryStore:
    """The slice of an async Redis client the ledger uses, kept in process.

    Used when the cache backend is not Redis. It is per process and lost on
    restart, which the warning at construction says (in production).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[bytes, float | None]] = {}

    async def get(self, key: str) -> bytes | None:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            value, expires_at = entry
            if expires_at is not None and expires_at <= now:
                del self._entries[key]
                return None
            return value

    async def mget(self, keys: list[str]) -> list[bytes | None]:
        return [await self.get(key) for key in keys]

    async def set(self, key: str, value: Any, ex: int | None = None) -> bool:
        now = time.monotonic()
        with self._lock:
            if len(self._entries) >= _MEMORY_MAX_ENTRIES:
                self._entries = {
                    k: v for k, v in self._entries.items() if v[1] is None or v[1] > now
                }
                if len(self._entries) >= _MEMORY_MAX_ENTRIES:
                    raise RevocationStoreError("in-memory revocation store is full")
            raw = value if isinstance(value, bytes) else str(value).encode()
            self._entries[key] = (raw, None if ex is None else now + ex)
        return True


class OIDCRevocationLedger:
    """Deny-list and revoked-before stamps for federated tokens.

    Args:
        store: An async client exposing ``get``, ``mget`` and ``set``. Built lazily from
            the cache Redis (the one the local JWT blacklist uses) when omitted.
        cache_prefix: Key namespace. Defaults to the cache configuration's.
    """

    def __init__(self, store: Any | None = None, cache_prefix: str | None = None):
        self._store = store
        self._cache_prefix = cache_prefix

    def _client(self) -> Any:
        """The store, built on first use.

        Selected the way the A2A nonce ledger and the AP2 replay guard select
        theirs: Redis when the deployment's cache backend *is* Redis
        (``CACHE_BACKEND=redis``), so revocations are shared by every worker and
        survive a restart; otherwise a process-local store, which keeps an
        OIDC-only deployment with no Redis working exactly as it did.
        A configured Redis whose client cannot be built is an error, never a
        quiet fall back to the per-process store: that would turn "revoked
        everywhere" into "revoked on one worker" without anyone choosing it.
        """
        if self._store is None:
            config = get_redis_cache_config()
            self._cache_prefix = self._cache_prefix or config.cache_prefix
            if getattr(get_storage_config(), "cache_backend", "") == "redis":
                try:
                    self._store = create_redis_client(config.url)
                except Exception as exc:
                    raise RevocationStoreError(type(exc).__name__) from exc
            else:
                self._store = _MemoryStore()
                if is_production_env():
                    logger.warning(
                        "oidc_revocation_store_per_process: CACHE_BACKEND is not "
                        "redis, so revoking a federated token or user takes effect "
                        "on this worker only and is lost on restart. Set "
                        "CACHE_BACKEND=redis (and CACHE_REDIS_URL) to share it."
                    )
        if self._cache_prefix is None:
            self._cache_prefix = get_redis_cache_config().cache_prefix
        return self._store

    def _deny_key(
        self, issuer: str, jti: str | None, uti: str | None, token: str
    ) -> str:
        """The store key a token is denied under (see the module docstring).

        ``jti`` first, then ``uti``, then a digest of the signed header and
        payload. Each form lives in its own namespace within the issuer's, so a
        ``jti`` and a ``uti`` that happen to read alike are different entries.
        """
        # Hashed: an identifier is provider-chosen text and a token is a credential.
        if jti:
            identity = f"{issuer}\0{jti}"
        elif uti:
            identity = f"{issuer}\0uti\0{uti}"
        else:
            identity = f"{issuer}\0signed\0{_signed_part(token)}"
        return (
            f"{self._cache_prefix}:oidc_denied:{credential_digest(identity.encode())}"
        )

    async def is_revoked(
        self,
        *,
        issuer: str,
        jti: str | None,
        token: str,
        user_id: str,
        issued_at: Any,
        uti: str | None = None,
    ) -> str | None:
        """Why the token is revoked, or ``None`` when it is not.

        Returns:
            ``"token"`` for a denied token, ``"user"`` for a token issued at or
            before the user's last invalidation.

        Raises:
            RevocationStoreError: The store could not be read.
        """
        try:
            client = self._client()
            # One round trip for both reads: the deny-list entry of this token
            # and the user's revoked-before stamp.
            denied, raw_stamp = await client.mget(
                [
                    self._deny_key(issuer, jti, uti, token),
                    revoked_at_prefix(str(self._cache_prefix)) + user_id,
                ]
            )
            if denied:
                return "token"
            stamp = parse_revoked_at(raw_stamp)
        except RevocationStoreError:
            raise
        except Exception as exc:
            raise RevocationStoreError(type(exc).__name__) from exc
        if stamp is None:
            return None
        # A token that cannot say when it was issued cannot be shown to postdate
        # the invalidation, so it does not get the benefit of the doubt.
        if not isinstance(issued_at, (int, float)) or int(issued_at) <= stamp:
            return "user"
        return None

    async def deny_token(
        self,
        *,
        issuer: str,
        jti: str | None,
        token: str,
        ttl_seconds: int,
        uti: str | None = None,
    ) -> None:
        """Refuse this token until it would have expired anyway.

        Raises:
            RevocationStoreError: The entry could not be written.
        """
        try:
            client = self._client()
            await client.set(
                self._deny_key(issuer, jti, uti, token), b"1", ex=max(1, ttl_seconds)
            )
        except RevocationStoreError:
            raise
        except Exception as exc:
            raise RevocationStoreError(type(exc).__name__) from exc

    async def revoke_user(self, user_id: str) -> None:
        """Refuse every token of ``user_id`` issued up to now.

        Raises:
            RevocationStoreError: The stamp could not be written.
        """
        try:
            client = self._client()
            await write_revoked_at(
                client, revoked_at_prefix(str(self._cache_prefix)) + user_id
            )
        except RevocationStoreError:
            raise
        except Exception as exc:
            raise RevocationStoreError(type(exc).__name__) from exc


__all__ = ["OIDCRevocationLedger", "RevocationStoreError"]
