"""The records-policy seam: which rules an institution assigned to a plugin.

A regime that governs a body of records (an education-records law, a health-records
law) is not a property of the deployment: one deployment can serve several
institutions, each under a different regime, and each regime reaches some plugins
and not others. :mod:`baselith.core.compliance.profile` answers a different
question -- how the *deployment* is configured -- and is deliberately global.

This module answers "for **this institution** and **this plugin**, which rules
apply?". Core keeps no assignment. The plugin that does (the compliance console)
registers a *resolver* for a regime at ``initialize``; a plugin that is subject to
the regime registers itself as a *consumer* and asks :func:`resolve_records_policy`
before it acts. Core imports neither, so a checkout without them has no resolver
and every plugin behaves exactly as it always did.

The answer has four shapes, and the difference between them matters:

* :attr:`PolicyStatus.ABSENT` -- no resolver is registered for the regime. The
  regime cannot apply here; the consumer proceeds unchanged.
* :attr:`PolicyStatus.UNASSIGNED` -- the resolver answered and the institution has
  assigned nothing to this plugin.
* :attr:`PolicyStatus.ASSIGNED` -- a policy applies. ``stale`` is true when the
  resolver could not be reached and the last policy it gave is being used.
* :attr:`PolicyStatus.UNAVAILABLE` -- a resolver is registered, did not answer,
  and no earlier answer is known. A consumer enforcing the regime must refuse the
  action rather than guess that nothing applies.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

#: How long an answer is reused before the resolver is asked again. A policy
#: change reaches a running process within this time, and a resolver backed by a
#: database is not queried on every model call.
CACHE_TTL_SECONDS = 15.0

#: How long a resolver may take before it counts as unavailable.
RESOLVER_TIMEOUT_SECONDS = 5.0


class EgressDestination(BaseModel):
    """A place an institution approved for its records to be sent to.

    ``provider`` names a model or service provider. ``host`` narrows the approval
    to one endpoint host; empty means any endpoint of that provider. ``basis``
    references the agreement or the institution's own determination (a contract
    id, a policy section): core records it and does not judge it.
    """

    model_config = ConfigDict(frozen=True)

    provider: str
    host: str = ""
    approved_by: str
    approved_at: datetime
    basis: str = ""

    def permits(self, provider: str, host: str | None) -> bool:
        """Whether a call to ``provider`` at ``host`` is covered by this approval."""
        if self.provider.lower() != provider.lower():
            return False
        return not self.host or (host or "").lower() == self.host.lower()


class RecordsPolicy(BaseModel):
    """The rules one institution assigned to one plugin under one regime.

    The fields are the ones every records regime needs. Anything a single regime
    adds stays in the plugin that owns that regime.

    Attributes:
        regime: The regime's identifier (``"ferpa"``).
        tenant_id: The institution.
        plugin: The plugin the rules apply to (its registry name).
        access_window_days: The longest a request to see the records may stay open.
        correction_decision_days: How long the institution takes to decide a
            request to correct a record. A policy of the institution, not a legal
            figure core knows.
        require_purpose: Whether reading one person's record needs a stated purpose.
        egress: The destinations approved for the records. Empty means the records
            stay on infrastructure the operator runs.
        version: Incremented on every change; a record of a decision can cite it.
    """

    model_config = ConfigDict(frozen=True)

    regime: str
    tenant_id: str
    plugin: str
    access_window_days: int = Field(default=45, ge=1, le=366)
    correction_decision_days: int = Field(default=30, ge=1, le=366)
    require_purpose: bool = True
    egress: tuple[EgressDestination, ...] = ()
    version: int = Field(default=1, ge=1)

    def approves(self, provider: str, host: str | None) -> bool:
        """Whether an approved destination covers ``provider`` at ``host``."""
        return any(d.permits(provider, host) for d in self.egress)


class PolicyStatus(str, Enum):
    """How a resolution ended."""

    ABSENT = "absent"
    UNASSIGNED = "unassigned"
    ASSIGNED = "assigned"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class PolicyResolution:
    """The answer of :func:`resolve_records_policy`."""

    status: PolicyStatus
    policy: RecordsPolicy | None = None
    stale: bool = False

    @property
    def enforced(self) -> bool:
        """Whether the consumer must apply the regime (or refuse, when it cannot tell)."""
        return self.status in (PolicyStatus.ASSIGNED, PolicyStatus.UNAVAILABLE)


#: A resolver answers ``(plugin, tenant_id)`` with the policy, or ``None`` for
#: nothing assigned. It may raise.
PolicyResolver = Callable[[str, str], Awaitable[RecordsPolicy | None]]

_RESOLVERS: dict[str, PolicyResolver] = {}
#: ``(regime, plugin, tenant)`` -> (when, answer). ``None`` caches "unassigned".
_CACHE: dict[tuple[str, str, str], tuple[float, RecordsPolicy | None]] = {}
#: The last policy a resolver gave, kept to carry on when it cannot be reached.
_LAST_KNOWN: dict[tuple[str, str, str], RecordsPolicy] = {}
#: Bumped whenever what is remembered for a regime is dropped. A resolution that
#: began before the bump finished with an answer the change may have made stale,
#: so it must not be written back (see :func:`resolve_records_policy`).
_EPOCH: dict[str, int] = {}
#: How many times one call asks again after an invalidation overtook it.
_MAX_ATTEMPTS = 3


def register_records_policy_resolver(regime: str, resolver: PolicyResolver) -> None:
    """Register (or replace) the source of ``regime``'s policies.

    Register it only once its store can answer. The resolver receives the plugin
    name and the institution's tenant id explicitly and must scope by them, never
    by an ambient tenant.
    """
    _RESOLVERS[regime] = resolver
    _forget(regime)


def unregister_records_policy_resolver(regime: str) -> None:
    """Remove a resolver and everything remembered from it."""
    _RESOLVERS.pop(regime, None)
    _forget(regime)


def reset_records_policy() -> None:
    """Forget every resolver, consumer and cached answer (tests and shutdown)."""
    _RESOLVERS.clear()
    _CONSUMERS.clear()
    _CACHE.clear()
    _LAST_KNOWN.clear()
    _EPOCH.clear()


def _forget(regime: str) -> None:
    _EPOCH[regime] = _EPOCH.get(regime, 0) + 1
    for table in (_CACHE, _LAST_KNOWN):
        for key in [k for k in table if k[0] == regime]:
            del table[key]


def invalidate_records_policy(
    regime: str, plugin: str | None = None, tenant_id: str | None = None
) -> None:
    """Drop cached answers so the next call asks the resolver (after a change).

    The last known policy is dropped too: a change the resolver made is newer than
    what was remembered.
    """
    _EPOCH[regime] = _EPOCH.get(regime, 0) + 1
    for table in (_CACHE, _LAST_KNOWN):
        for key in list(table):
            if (
                key[0] == regime
                and (plugin is None or key[1] == plugin)
                and (tenant_id is None or key[2] == tenant_id)
            ):
                del table[key]


async def resolve_records_policy(
    regime: str, plugin: str, tenant_id: str
) -> PolicyResolution:
    """The policy ``tenant_id`` assigned to ``plugin`` under ``regime``.

    Never raises. Answers are reused for :data:`CACHE_TTL_SECONDS`. When the
    resolver cannot be reached the last policy it gave is returned with
    ``stale=True``; with none known the status is
    :attr:`PolicyStatus.UNAVAILABLE`.
    """
    key = (regime, plugin, tenant_id)
    result = PolicyResolution(PolicyStatus.UNAVAILABLE)
    for attempt in range(_MAX_ATTEMPTS):
        resolver = _RESOLVERS.get(regime)
        if resolver is None:
            return PolicyResolution(PolicyStatus.ABSENT)
        cached = _CACHE.get(key)
        if cached is not None and time.monotonic() - cached[0] < CACHE_TTL_SECONDS:
            return _resolution(cached[1])
        epoch = _EPOCH.get(regime, 0)
        try:
            policy = await asyncio.wait_for(
                resolver(plugin, tenant_id), RESOLVER_TIMEOUT_SECONDS
            )
        except (
            Exception
        ) as exc:  # an unanswered question never reads as "nothing applies"
            logger.error(
                "records_policy_resolver_failed",
                extra={"regime": regime, "plugin": plugin, "error": type(exc).__name__},
            )
            known = _LAST_KNOWN.get(key)
            if known is not None:
                return PolicyResolution(PolicyStatus.ASSIGNED, known, stale=True)
            return PolicyResolution(PolicyStatus.UNAVAILABLE)
        result = _resolution(policy)
        if _EPOCH.get(regime, 0) != epoch:
            # A change was announced while the resolver was answering: what it
            # returned may predate the change. Remembering it would keep a
            # withdrawn (or missing) policy alive for the length of the cache,
            # so ask again instead, and write nothing back from the stale answer.
            continue
        _CACHE[key] = (time.monotonic(), policy)
        if policy is None:
            _LAST_KNOWN.pop(key, None)
        else:
            _LAST_KNOWN[key] = policy
        return result
    return result


def _resolution(policy: RecordsPolicy | None) -> PolicyResolution:
    if policy is None:
        return PolicyResolution(PolicyStatus.UNASSIGNED)
    return PolicyResolution(PolicyStatus.ASSIGNED, policy)


# --------------------------------------------------------------------------- #
# Consumers
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ConsumerCheck:
    """One thing a consumer reports about how it applies a policy.

    ``detail`` is a short fact for the operator (a provider name, a setting
    value). It never carries a secret or a person's data.
    """

    name: str
    ok: bool
    detail: str = ""


#: A consumer's report for one institution: what it enforces and what it lacks.
ConsumerReporter = Callable[[str], Awaitable[Sequence[ConsumerCheck]]]


@dataclass(frozen=True)
class PolicyConsumer:
    """A plugin that applies a regime's policy."""

    plugin: str
    regime: str
    reporter: ConsumerReporter | None = None


_CONSUMERS: dict[tuple[str, str], PolicyConsumer] = {}


def register_policy_consumer(
    plugin: str, regime: str, reporter: ConsumerReporter | None = None
) -> None:
    """Declare that ``plugin`` applies ``regime``'s policy (call at ``initialize``).

    ``reporter(tenant_id)`` lets the console show, for one institution, what the
    plugin actually enforces (the destinations its model calls reach, whether its
    store is durable). Without one the console can only list the plugin.
    """
    _CONSUMERS[(regime, plugin)] = PolicyConsumer(plugin, regime, reporter)


def unregister_policy_consumer(plugin: str, regime: str) -> None:
    """Remove a consumer. Does nothing when it is not registered."""
    _CONSUMERS.pop((regime, plugin), None)


def registered_policy_consumers(
    regime: str | None = None,
) -> tuple[PolicyConsumer, ...]:
    """The registered consumers, of one regime or of all, in registration order."""
    return tuple(c for (r, _), c in _CONSUMERS.items() if regime is None or r == regime)


__all__ = [
    "CACHE_TTL_SECONDS",
    "RESOLVER_TIMEOUT_SECONDS",
    "ConsumerCheck",
    "ConsumerReporter",
    "EgressDestination",
    "PolicyConsumer",
    "PolicyResolution",
    "PolicyResolver",
    "PolicyStatus",
    "RecordsPolicy",
    "invalidate_records_policy",
    "register_policy_consumer",
    "register_records_policy_resolver",
    "registered_policy_consumers",
    "reset_records_policy",
    "resolve_records_policy",
    "unregister_policy_consumer",
    "unregister_records_policy_resolver",
]
