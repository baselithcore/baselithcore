"""The cached JWKS of the OIDC relying party: when to serve it, refresh it, refuse.

Split out of :mod:`baselith.core.auth.oidc` (file-size cap). The policy is
stale-while-revalidate, because the verifier runs in the request path and the
identity provider is a third party whose latency is not ours to inherit:

* **Fresh** (younger than ``OIDC_JWKS_MAX_AGE_SECONDS``): served as is.
* **Old** (past the max age, inside the hard ceiling): served as is, *and* one
  background thread fetches a replacement. Exactly one: the fetch lock is taken
  without waiting, so every caller that finds a fetch in flight just keeps its
  stale set. Nobody waits for the provider, and no request-path worker thread is
  held for its latency. A failed refresh is logged at ERROR and not retried for
  :data:`_JWKS_FAILURE_BACKOFF_S`; the last known set keeps verifying, so an
  outage at the provider does not sign everyone out. A key the provider
  withdrew is honoured again from the request after the refresh lands.
* **Unknown ``kid``** (a key rotation, or a forged header): the caller cannot
  decide without a newer set, so it waits for *one* fetch shared by every caller
  that needs it, bounded by :data:`_JWKS_WAIT_S`. A forced refresh happens at
  most once per :data:`_JWKS_REFRESH_COOLDOWN_S`, because the header is
  unverified: without the cooldown every forged token would cost an outbound
  call to the provider.
* **No set at all** (first use) or **past the hard ceiling** (a set so old that
  serving it would be guessing): callers wait for the single shared fetch, and a
  failure refuses them (fail closed) instead of falling back on anything.

State lives on the verifier (``_jwk_set``, ``_last_fetch_at``, ...) so that a
host class and its tests see one cache; the mixin only owns the policy.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import jwt

from baselith.core.auth.types import InvalidTokenError
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

# Minimum spacing between two forced JWKS re-fetches. An unknown ``kid`` is
# caller-controlled (the token header is unverified), so without this every
# forged token would cost one outbound call to the IdP - a free amplifier
# that can exhaust the worker-thread pool and get the server rate-limited by
# the IdP, breaking real logins. A genuine key rotation is picked up at most
# this many seconds late.
_JWKS_REFRESH_COOLDOWN_S = 60.0
# After a failed fetch, fail fast for this long instead of letting every
# request queue up behind another full fetch timeout.
_JWKS_FAILURE_BACKOFF_S = 5.0
# A cached set older than this is not served any more, whatever the provider's
# reachability: too long a window for a withdrawn key to keep verifying. Never
# shorter than twice the configured max age (see ``_jwks_ceiling``).
_JWKS_HARD_CEILING_S = 24 * 3600.0
# Longest a caller waits for a fetch somebody else started (one discovery call
# plus one JWKS call, each bounded by the 5 s fetch timeout, plus slack). A
# fetch that outlives it is not worth holding a worker thread for.
_JWKS_WAIT_S = 15.0

_REFRESH_THREAD_NAME = "oidc-jwks-refresh"


class OIDCJWKSMixin:
    """Signing-key lookup over a cached, self-refreshing JWKS.

    The host class provides ``_jwks_max_age``, calls :meth:`_init_jwks_cache`
    from its constructor and implements :meth:`_load_jwk_set` (the one place
    that talks to the provider, so the host's own transport rules apply).
    """

    _jwks_max_age: float
    _jwk_set: jwt.PyJWKSet | None
    _last_fetch_at: float
    _last_failure_at: float | None
    _fetch_lock: threading.Lock
    _refresh_thread: threading.Thread | None

    def _init_jwks_cache(self) -> None:
        self._jwk_set = None
        self._last_fetch_at = 0.0
        self._last_failure_at = None
        self._fetch_lock = threading.Lock()
        self._refresh_thread = None

    def _load_jwk_set(self) -> jwt.PyJWKSet:
        """Fetch and parse the provider's JWKS (sync, may raise)."""
        raise NotImplementedError

    @property
    def _jwks_ceiling(self) -> float:
        """Age beyond which the cached set is no longer served."""
        return max(_JWKS_HARD_CEILING_S, 2 * self._jwks_max_age)

    def _resolve_signing_key(self, token: str) -> Any:
        """Fetch the signing key for ``token`` (sync; offloaded by callers)."""
        kid = jwt.get_unverified_header(token).get("kid")
        if not kid:
            raise InvalidTokenError("OIDC token header is missing 'kid'")
        jwk_set = self._fetch_jwk_set()
        try:
            return jwk_set[kid].key
        except KeyError:
            # Unknown kid: likely key rotation. Refresh once, still through
            # the pinned path, before giving up.
            jwk_set = self._fetch_jwk_set(refresh=True)
            return jwk_set[kid].key

    def _fetch_jwk_set(self, *, refresh: bool = False) -> jwt.PyJWKSet:
        """The JWKS to verify with, fetched through the SSRF-pinned path.

        Call with ``refresh=True`` when a ``kid`` is missing from the set the
        caller got. A refresh inside the cooldown returns the cached set
        unchanged, so the caller's lookup fails as it would have after a fetch
        that did not contain the ``kid``. Every fetch goes through the host's
        pinned transport - there is no fallback to an unguarded HTTP call.

        Raises:
            InvalidTokenError: A fetch failed within the backoff window, a
                fetch in flight outlived the wait bound, or the cached set is
                past the hard ceiling and the provider cannot be reached.
        """
        cached = self._jwk_set
        if cached is not None:
            age = time.monotonic() - self._last_fetch_at
            if age < self._jwks_ceiling:
                if refresh:
                    if age < _JWKS_REFRESH_COOLDOWN_S:
                        return cached
                elif age < self._jwks_max_age:
                    return cached
                else:
                    self._refresh_in_background()
                    return cached
        return self._fetch_shared(refresh=refresh)

    def _is_current(self, refresh: bool) -> bool:
        """Whether the cached set answers a caller that is about to fetch."""
        if self._jwk_set is None:
            return False
        age = time.monotonic() - self._last_fetch_at
        if age >= self._jwks_ceiling:
            return False
        return age < (_JWKS_REFRESH_COOLDOWN_S if refresh else self._jwks_max_age)

    def _in_failure_backoff(self) -> bool:
        failed_at = self._last_failure_at
        return failed_at is not None and (
            time.monotonic() - failed_at < _JWKS_FAILURE_BACKOFF_S
        )

    def _fetch_now(self) -> jwt.PyJWKSet:
        """Fetch and store the set. The caller holds ``_fetch_lock``."""
        try:
            jwk_set = self._load_jwk_set()
        except Exception:
            self._last_failure_at = time.monotonic()
            raise
        self._jwk_set = jwk_set
        self._last_fetch_at = time.monotonic()
        self._last_failure_at = None
        return jwk_set

    def _fetch_shared(self, *, refresh: bool) -> jwt.PyJWKSet:
        """Wait for the single in-flight fetch, or be the one that makes it."""
        if not self._fetch_lock.acquire(timeout=_JWKS_WAIT_S):
            raise InvalidTokenError("OIDC JWKS temporarily unavailable")
        try:
            cached = self._jwk_set
            if cached is not None and self._is_current(refresh):
                # A concurrent caller refreshed while we waited.
                return cached
            if self._in_failure_backoff():
                raise InvalidTokenError("OIDC JWKS temporarily unavailable")
            # A set past the ceiling is the only one a failed fetch must not
            # fall back on; a forced refresh never pretends the kid was looked
            # for either, so both re-raise.
            past_ceiling = (
                cached is not None
                and time.monotonic() - self._last_fetch_at >= self._jwks_ceiling
            )
            try:
                return self._fetch_now()
            except Exception as exc:
                if past_ceiling:
                    logger.error(
                        "oidc_jwks_past_ceiling_refusing: %s; the last known key "
                        "set is older than the hard ceiling (%d s) and the "
                        "provider cannot be reached, so OIDC tokens are refused "
                        "until it can be.",
                        type(exc).__name__,
                        int(self._jwks_ceiling),
                    )
                    raise InvalidTokenError("OIDC JWKS unavailable") from exc
                raise
        finally:
            self._fetch_lock.release()

    def _refresh_in_background(self) -> None:
        """Start the one refresh of an old set, unless one is running or due later.

        Never waits: the lock is tried without blocking, and the thread that
        gets it hands it to the worker, which releases it when the fetch ends.
        """
        if self._in_failure_backoff():
            return
        if not self._fetch_lock.acquire(blocking=False):
            return  # a fetch is in flight; the next request gets its result
        if self._is_current(refresh=False):
            self._fetch_lock.release()  # refreshed between our look and our lock
            return
        worker = threading.Thread(
            target=self._refresh_worker, name=_REFRESH_THREAD_NAME, daemon=True
        )
        try:
            worker.start()
        except RuntimeError as exc:
            self._fetch_lock.release()
            logger.error(
                "oidc_jwks_refresh_not_started: %s; the last known key set keeps "
                "serving and the refresh is retried on a later request.",
                type(exc).__name__,
            )
            return
        self._refresh_thread = worker

    def _refresh_worker(self) -> None:
        """Body of the background refresh; owns ``_fetch_lock`` until it ends."""
        try:
            self._fetch_now()
        except Exception as exc:
            logger.error(
                "oidc_jwks_refresh_failed_serving_stale: %s; the last known key "
                "set keeps verifying and the fetch is retried shortly. A key the "
                "provider withdrew is honoured again once it is reachable.",
                type(exc).__name__,
            )
        finally:
            self._fetch_lock.release()


__all__ = [
    "OIDCJWKSMixin",
]
