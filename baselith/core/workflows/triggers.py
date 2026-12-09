"""Inbound trigger authentication.

A trigger is a webhook *into* the framework: an external system tells a
workflow to run. It reuses the outbound webhooks' signature scheme
(``X-Baselith-Signature: t=<unix_ts>,v1=<hex_hmac_sha256>``, see
:mod:`baselith.core.webhooks.signing`) so a sender needs one signer for both
directions, and adds what an inbound endpoint needs on top: a bounded body,
and refusal of a signature that was already used inside its freshness window
(a captured request cannot be replayed).

The configured secret is a *master* secret. Each workflow signs with a key
derived from it and the workflow id (:func:`derive_workflow_secret`), so a
request captured for one workflow is not valid for another, and handing a
partner the key of one workflow grants nothing else. The key is shown to
operators with ``baselith workflow trigger-secret <id>``.

Replay memory is shared across workers when the deployment's cache backend is
Redis (``CACHE_BACKEND=redis``): each signature is claimed with an atomic
``SET NX EX``, so a captured request is accepted once *fleet-wide* instead of
once per worker. Without Redis it is process-local, and a call Redis cannot
answer degrades to the process-local memory (rate-limited warning), which is the
protection the deployment had before the shared store existed.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from collections import OrderedDict
from typing import Final, cast

from pydantic import SecretStr

from baselith.core.security.replay_ledger import (
    DegradeNotice,
    RedisClaimLedger,
    ReplayLedgerUnavailableError,
    shared_redis_client,
)
from baselith.core.webhooks.signing import (
    SIGNATURE_HEADER,
    parse_signature_header,
    verify_signature,
)

__all__ = [
    "MAX_TRIGGER_BODY_BYTES",
    "SIGNATURE_HEADER",
    "TriggerAuthError",
    "TriggerVerifier",
    "derive_workflow_secret",
]

#: Largest body a trigger accepts (1 MiB).
MAX_TRIGGER_BODY_BYTES = 1024 * 1024
_MAX_REMEMBERED = 10_000
#: "Look the shared ledger up from the deployment's configuration."
_AUTO: Final = object()


def derive_workflow_secret(master: str, workflow_id: str) -> str:
    """The signing key of one workflow, derived from the master secret.

    Args:
        master: The configured ``WORKFLOWS_TRIGGER_SECRET``.
        workflow_id: The workflow the key is for.

    Returns:
        A hex string to use as the HMAC secret when signing that workflow's
        trigger requests.
    """
    return hmac.new(
        master.encode("utf-8"),
        f"baselith-workflow-trigger:{workflow_id}".encode(),
        hashlib.sha256,
    ).hexdigest()


class TriggerAuthError(PermissionError):
    """A trigger request failed authentication."""

    def __init__(self, reason: str, *, replay: bool = False) -> None:
        super().__init__(reason)
        self.replay = replay


class TriggerVerifier:
    """Verifies trigger signatures and rejects replays."""

    def __init__(
        self,
        secret: SecretStr | None,
        tolerance_seconds: int,
        shared_ledger: RedisClaimLedger | None | object = _AUTO,
    ) -> None:
        """
        Args:
            secret: The shared secret; ``None`` makes every request fail.
            tolerance_seconds: Freshness window of the signed timestamp.
            shared_ledger: Where replays are remembered across workers. Left
                unset it is built from the deployment's cache backend (Redis
                when ``CACHE_BACKEND=redis``); ``None`` keeps the memory
                process-local.
        """
        self._secret = secret
        self._tolerance = tolerance_seconds
        # A signature verifies while its timestamp is within ``tolerance`` of
        # now in either direction, so one stamped ``tolerance`` seconds ahead is
        # still acceptable ``2 * tolerance`` after it was first seen. Forgetting
        # it sooner would let a captured future-dated request through twice.
        self._remember_seconds = 2 * tolerance_seconds + 1
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._shared = shared_ledger
        self._degraded = DegradeNotice("Workflow trigger replay guard")

    @property
    def configured(self) -> bool:
        """Whether a secret is set; without one no trigger can be served."""
        return self._secret is not None and bool(self._secret.get_secret_value())

    def verify(self, workflow_id: str, body: bytes, header: str | None) -> None:
        """Authenticate one request.

        The signature covers the body and is made with the workflow's derived
        key, so it is valid for this workflow only.

        Raises:
            TriggerAuthError: No secret configured, header missing or
                malformed, bad or stale signature, or a replay.
        """
        key = self._authenticate(workflow_id, body, header)
        if not self._claim(key):
            raise TriggerAuthError("signature already used", replay=True)

    async def verify_async(
        self, workflow_id: str, body: bytes, header: str | None
    ) -> None:
        """:meth:`verify` for a request handler: the shared claim is off the loop.

        The signature check and the process-local memory run on the event
        loop, as before (no await between "seen?" and "remember", so two
        deliveries of one request still have exactly one winner); only the
        network round trip of the cross-worker claim goes to a worker thread,
        so a slow Redis stalls this request and not every request.

        Raises:
            TriggerAuthError: As :meth:`verify`.
        """
        key = self._authenticate(workflow_id, body, header)
        if not await self._claim_async(key):
            raise TriggerAuthError("signature already used", replay=True)

    def _authenticate(self, workflow_id: str, body: bytes, header: str | None) -> str:
        """Check the signature; the replay key of the request when it holds."""
        if not self.configured or self._secret is None:
            raise TriggerAuthError("trigger secret is not configured")
        if not header:
            raise TriggerAuthError("missing signature")
        if not verify_signature(
            derive_workflow_secret(self._secret.get_secret_value(), workflow_id),
            body,
            header,
            tolerance_seconds=self._tolerance,
        ):
            raise TriggerAuthError("invalid or expired signature")
        # Keyed on the parsed signature, not the raw header: the parser is
        # lenient (extra parts, whitespace, reordering, ``t=0<ts>``), so one
        # captured request had unlimited spellings that all verified and none
        # of which matched the remembered string.
        _, signature = parse_signature_header(header)
        return f"{workflow_id}:{(signature or header).lower()}"

    def _shared_ledger(self) -> RedisClaimLedger | None:
        """The cross-worker ledger, resolved from the configuration on first use."""
        if self._shared is _AUTO:
            client = shared_redis_client()
            self._shared = (
                RedisClaimLedger(client, "workflow-trigger") if client else None
            )
        return cast("RedisClaimLedger | None", self._shared)

    def _claim(self, key: str) -> bool:
        """Record ``key`` as used; ``False`` when it already was."""
        ledger = self._shared_ledger()
        if ledger is not None:
            try:
                if not ledger.claim(key, self._remember_seconds):
                    return False
            except ReplayLedgerUnavailableError as exc:
                self._degraded(exc)
            else:
                # First use across the fleet. Remember it here too, so a request
                # seen while Redis was reachable is still refused if it later is
                # not.
                self._remember_locally(key)
                return True
        return self._claim_locally(key)

    async def _claim_async(self, key: str) -> bool:
        """:meth:`_claim` with the shared ledger's round trip off the loop."""
        ledger = self._shared_ledger()
        if ledger is not None:
            try:
                first = await ledger.aclaim(key, self._remember_seconds)
            except ReplayLedgerUnavailableError as exc:
                self._degraded(exc)
            else:
                if not first:
                    return False
                self._remember_locally(key)
                return True
        return self._claim_locally(key)

    def _claim_locally(self, key: str) -> bool:
        now = time.time()
        self._evict(now)
        if key in self._seen:
            return False
        self._seen[key] = now
        return True

    def _remember_locally(self, key: str) -> None:
        now = time.time()
        self._evict(now)
        self._seen[key] = now

    def _evict(self, now: float) -> None:
        horizon = now - self._remember_seconds
        while self._seen:
            oldest_key, stamp = next(iter(self._seen.items()))
            if stamp >= horizon and len(self._seen) < _MAX_REMEMBERED:
                break
            self._seen.pop(oldest_key)
