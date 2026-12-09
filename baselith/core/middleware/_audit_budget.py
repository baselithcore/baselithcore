"""A bounded audit-write budget for the rejections nothing else meters.

Outcomes of :meth:`SecurityManager.enforce_auth` that used to append one durable
audit row per request with no limit of their own:

* a request with **no credential** at all, which is deliberately not charged to
  the ``authfail`` window (it is not a guess),
* a **presented credential that did not verify**, whose 401 is charged to that
  window only up to its limit (the budget below is what bounds the rows once the
  window is disabled, and keeps the first guesses on record regardless of what a
  credential-less flood from the same address did), and
* an authenticated principal that lacks the role (**403**), which is rejected
  before the per-identity limiter runs.

With a durable audit sink every row is an fsync'd transaction on the default
executor, kept for the retention horizon, so a loop of ``curl`` against any
``require_*`` route was a disk, executor and retention amplifier that even a
per-IP proxy cap leaves open.

:class:`AuditBudget` puts two budgets in front of the write, per outcome
(``unauthorized`` = no credential, ``invalid_credential`` = a credential that did
not verify, ``forbidden``; one never spends another's):

* a **per-source** budget: the client bucket for the first two, the credential
  that authenticated for a 403 (:func:`forbidden_source`), because every API key
  of a role class maps to ONE principal and a budget keyed on that would let one
  key holder spend all the others'; and
* a **global ceiling** across all sources of the outcome, so a flood that rotates
  its source cannot write ``budget x sources`` rows. It is charged only for rows
  that passed the per-source budget, so one noisy source cannot spend it.

The first ``budget`` events of a source are recorded verbatim, which is what an
investigation needs; the rest are counted (``security_events_total
{reason="audit_suppressed"}``) and written as **one** summary row per window
("N further AUTH_FAILED suppressed for <source>"; "...across all sources" for the
ceiling). Both run on the rate limiter the request path already uses (Redis
sliding window shared across replicas, per-process window when Redis is down),
under their own ``auditbudget`` keys so they never spend the ``authfail`` window.

The budget applies only while a sink other than the plain logger is attached
(``AUDIT_ENABLED`` with a database or file sink): the logger sink costs nothing
per row, and the per-request ``AUDIT | AUTH`` log line is written regardless, so
a deployment without a durable trail pays no extra limiter round trip per
rejected request.

The budget decides about an audit row, never about a response, and never about an
alert: it asks :meth:`RateLimiter.charge`, which neither raises (a 429 would mean
"over budget"; a fail-closed 503 would change the answer to the client) nor moves
``security_events_total{reason="rate_limited"}``. An outage of the shared counter
falls to the per-process window, logged at most once a minute. A limiter that
breaks outright records the event: losing evidence is the worse failure here.
"""

from __future__ import annotations

import asyncio
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from baselith.core.middleware._quiet_log import warn_at_most_once_a_minute
from baselith.core.middleware._security_metrics import SECURITY_EVENTS
from baselith.core.observability import audit as _audit
from baselith.core.observability.logging import get_logger
from baselith.core.security.digest import credential_digest

if TYPE_CHECKING:
    from baselith.core.config import SecurityConfig
    from baselith.core.middleware.rate_limiter import RateLimiter

logger = get_logger(__name__)

#: Rows per source and window when the ``authfail`` window is disabled (``None``)
#: or malformed: switching the throttle off must not switch the audit cap off.
DEFAULT_BUDGET = 20

#: An authenticated principal that is refused is evidence about a known actor,
#: not an anonymous spray, so its budget is this many times the unauthenticated
#: one. Still bounded: the identity is one credential, not an address pool.
FORBIDDEN_BUDGET_FACTOR = 5

#: Across all sources of one outcome, rows per window are capped at this many
#: times the per-source budget. Derived from the same setting: no new variable.
GLOBAL_BUDGET_FACTOR = 10

#: Open aggregates (one per source and outcome with suppressed events). Past it a
#: suppressed event is still counted, its summary is not kept.
MAX_PENDING_BURSTS = 1024

#: How long an event's verdict "over budget" is reused without asking the limiter
#: again. A flood from one source (or past the ceiling) is folded into its
#: summary at memory speed instead of one limiter round trip per request. Short
#: on purpose: the sliding window decides when a source is admitted again, this
#: only delays that by at most this long.
OVER_MEMO_SECONDS = 1.0

#: Verdicts remembered at once; past it a verdict is simply asked for again.
MAX_OVER_MEMO = 1024

#: Distinct request paths a summary row lists, and the longest one kept. A path
#: parameter makes the path attacker-chosen.
MAX_SAMPLE_PATHS = 5
_MAX_PATH_CHARS = 256


def budget_limit(config: SecurityConfig, kind: str) -> int:
    """Audit rows allowed per source and window for an outcome.

    Reuses the ``AUTH_FAILURE_LIMIT_PER_MINUTE`` setting, so an operator who
    sized the failure throttle sized this too, and no new variable exists.

    Args:
        config: The security configuration.
        kind: ``"unauthorized"`` (no credential), ``"invalid_credential"`` (a
            credential that did not verify) or ``"forbidden"``.

    Returns:
        A positive row count.
    """
    configured = getattr(config, "auth_failure_limit_per_minute", None)
    base = (
        configured
        if isinstance(configured, int)
        and not isinstance(configured, bool)
        and configured > 0
        else DEFAULT_BUDGET
    )
    return base * FORBIDDEN_BUDGET_FACTOR if kind == "forbidden" else base


def global_budget_limit(config: SecurityConfig, kind: str) -> int:
    """Audit rows allowed per window across ALL sources of an outcome."""
    return budget_limit(config, kind) * GLOBAL_BUDGET_FACTOR


def forbidden_source(user: Any, auth_header: str | None) -> tuple[str, str]:
    """What a 403's audit budget is per, and how its summary names it.

    An API key authenticates as ``<class>:<fingerprint>`` by default, but with
    ``API_KEY_PER_KEY_PRINCIPAL=false`` every key of a role class shares one
    principal (``user-api``, ``admin-api``, ``job-service``, ``scoped-api``), and
    keying on the principal alone would let one key holder spend every other
    key's budget. The budget is therefore keyed on the credential's digest, the very one the request limiter keys its
    per-key bucket on (:func:`~baselith.core.security.digest.credential_digest`),
    never the credential, in the limiter key or in the summary. It is taken from
    the header that *authenticated* (``auth_header``), not from ``X-API-Key``
    as such: a caller can put any value there beside a working
    ``Authorization`` key, and a budget per such value would be a budget per
    request. A JWT/OIDC principal is its tenant and user, whichever token
    carries it.

    Args:
        user: The authenticated principal.
        auth_header: The ``Authorization`` value that authenticated it (or the
            ``ApiKey <key>`` the ``X-API-Key`` header was normalised to).

    Returns:
        ``(source, label)``: the budget key's source part, and the same source
        with the digest cut to a short fingerprint, for the summary row.
    """
    principal = f"{getattr(user, 'tenant_id', None) or 'default'}:"
    principal += str(user.user_id)[:128]
    scheme, _, credential = (auth_header or "").partition(" ")
    if scheme.lower() != "apikey" or not credential:
        return principal, principal
    digest = credential_digest(credential.encode())
    return f"{principal}:api:{digest}", f"{principal}:api:{digest[:8]}"


@dataclass
class _Burst:
    """Suppressed events of one source and outcome, awaiting their summary row."""

    kind: str
    source: str
    ip_address: str | None
    user_id: str | None
    window_seconds: int
    budget: int
    scope: str
    handle: asyncio.TimerHandle
    count: int = 0
    paths: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)


class AuditBudget:
    """Per-source audit budget with one summary row per window.

    One instance lives on each :class:`~baselith.core.middleware.security.SecurityManager`.
    Its aggregates are process-local (a summary describes what *this* replica
    suppressed); the budget itself is the limiter's, so with Redis it is shared.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._bursts: dict[str, _Burst] = {}
        # budget key -> instant until which "over budget" is reused.
        self._over: dict[str, float] = {}
        self._clock = clock
        _LIVE.add(self)

    async def admit(
        self,
        limiter: RateLimiter,
        config: SecurityConfig,
        *,
        kind: str,
        source: str,
        path: str,
        ip_address: str,
        user_id: str | None = None,
        label: str | None = None,
    ) -> bool:
        """Spend one unit of a source's budget; say whether to write the row.

        Args:
            limiter: The request path's rate limiter.
            config: The security configuration (budget size and window).
            kind: ``"unauthorized"`` (no credential), ``"invalid_credential"``
                (a credential that did not verify) or ``"forbidden"``.
            source: What the budget is per: the client bucket for an
                unauthenticated request, the credential for a refused one.
            path: The requested path, sampled into the summary row.
            ip_address: The client address, for the summary row.
            user_id: The refused principal, for the summary row.
            label: How the summary names ``source`` when the source itself must
                not be written down (a credential digest); defaults to it.

        Returns:
            ``True`` to write the event as usual, ``False`` when the source (or
            the outcome as a whole) is over budget and the event was folded
            into its pending summary.
        """
        if not _durable_sink_attached():
            return True
        window = int(config.rate_limit_window_seconds)
        shown = label or source
        key = f"auditbudget:{kind}:{source}"
        ceiling_key = f"auditbudget-all:{kind}"
        limit = budget_limit(config, kind)
        ceiling = global_budget_limit(config, kind)
        # A source (or the whole outcome) already known to be over budget is
        # folded into its summary without another limiter round trip.
        verdict: Literal["admitted", "first_over", "second_over"] | None = (
            self._remembered_over(key, ceiling_key)
        )
        if verdict is None:
            # One round trip for both budgets. Only a row the source's own
            # budget admits is charged to the outcome's ceiling, so one noisy
            # source cannot spend everyone's.
            verdict = await _charge_budgets(
                limiter,
                (key, limit),
                (ceiling_key, ceiling),
                window,
                f"auditbudget:{kind}",
            )
            if verdict == "first_over":
                self._remember_over(key)
            elif verdict == "second_over":
                self._remember_over(ceiling_key)
        if verdict == "first_over":
            self._suppress(
                key,
                kind=kind,
                source=shown,
                path=path,
                ip_address=ip_address,
                user_id=user_id,
                window_seconds=window,
                budget=limit,
            )
            return False
        if verdict == "second_over":
            self._suppress(
                ceiling_key,
                kind=kind,
                source="*",
                path=path,
                ip_address=None,
                user_id=None,
                window_seconds=window,
                budget=ceiling,
                scope="all_sources",
                sample=shown,
            )
            return False
        return True

    def _remembered_over(
        self, key: str, ceiling_key: str
    ) -> Literal["first_over", "second_over"] | None:
        """The "over budget" verdict still being reused for this event, if any."""
        if not self._over:
            return None
        now = self._clock()
        if (until := self._over.get(key)) is not None:
            if until > now:
                return "first_over"
            del self._over[key]
        if (until := self._over.get(ceiling_key)) is not None:
            if until > now:
                return "second_over"
            del self._over[ceiling_key]
        return None

    def _remember_over(self, key: str) -> None:
        """Reuse "over budget" for ``key`` for :data:`OVER_MEMO_SECONDS`."""
        now = self._clock()
        if len(self._over) >= MAX_OVER_MEMO:
            self._over = {k: u for k, u in self._over.items() if u > now}
            if len(self._over) >= MAX_OVER_MEMO:
                return  # full of live entries: ask the limiter instead
        self._over[key] = now + OVER_MEMO_SECONDS

    def _suppress(
        self,
        key: str,
        *,
        kind: str,
        source: str,
        path: str,
        ip_address: str | None,
        user_id: str | None,
        window_seconds: int,
        budget: int,
        scope: str = "source",
        sample: str | None = None,
    ) -> None:
        SECURITY_EVENTS.labels(reason="audit_suppressed").inc()
        burst = self._bursts.get(key)
        if burst is None:
            # The cap bounds per-source aggregates; a ceiling aggregate is one
            # per outcome, and is what is left to say when the sources overflow.
            if scope == "source" and len(self._bursts) >= MAX_PENDING_BURSTS:
                return
            burst = _Burst(
                kind=kind,
                source=source,
                ip_address=ip_address,
                user_id=user_id,
                window_seconds=window_seconds,
                budget=budget,
                scope=scope,
                handle=asyncio.get_running_loop().call_later(
                    window_seconds, self._flush, key
                ),
            )
            self._bursts[key] = burst
        burst.count += 1
        shown = path[:_MAX_PATH_CHARS]
        if len(burst.paths) < MAX_SAMPLE_PATHS and shown not in burst.paths:
            burst.paths.append(shown)
        if sample is not None and len(burst.sources) < MAX_SAMPLE_PATHS:
            if (name := sample[:_MAX_PATH_CHARS]) not in burst.sources:
                burst.sources.append(name)

    def _flush(self, key: str) -> None:
        """Write the summary row of one source and forget its aggregate."""
        burst = self._bursts.pop(key, None)
        if burst is None:
            return
        burst.handle.cancel()
        everywhere = burst.scope == "all_sources"
        summary = (
            f"{burst.count} further AUTH_FAILED ({burst.kind}) events suppressed "
            + (
                f"across all sources: the {burst.budget}-row ceiling was reached "
                if everywhere
                else f"for {burst.source} "
            )
            + f"within {burst.window_seconds}s"
        )
        details: dict[str, Any] = {
            "summary": summary,
            "suppressed": burst.count,
            "window_seconds": burst.window_seconds,
            "source": burst.source,
            "kind": burst.kind,
            "scope": burst.scope,
            "budget": burst.budget,
            "paths": list(burst.paths),
        }
        if everywhere:
            details["sources"] = list(burst.sources)
        _audit.audit_emit(
            _audit.AuditEventType.AUTH_FAILED,
            user_id=burst.user_id,
            resource=burst.paths[0] if burst.paths else None,
            action=f"{burst.kind}_suppressed",
            success=False,
            ip_address=burst.ip_address,
            details=details,
        )

    def drain(self) -> None:
        """Write every pending summary now (shutdown, and tests)."""
        for key in list(self._bursts):
            self._flush(key)


def _durable_sink_attached() -> bool:
    """Whether a row costs more than a log line, i.e. whether to budget it."""
    sinks = getattr(_audit.get_audit_logger(), "sinks", None)
    if not isinstance(sinks, (list, tuple)):
        return True
    return any(not isinstance(sink, _audit.LoggerAuditSink) for sink in sinks)


async def _charge_budgets(
    limiter: RateLimiter,
    first: tuple[str, int],
    second: tuple[str, int],
    window_seconds: int,
    tag: str,
) -> Literal["admitted", "first_over", "second_over"]:
    """Charge the source's budget, then the ceiling when the source admits it.

    A limiter that breaks outright admits the row: losing evidence is the worse
    failure here.
    """
    try:
        return await limiter.charge_pair(first, second, window_seconds, tag=tag)
    except Exception:
        warn_at_most_once_a_minute(
            logger,
            "audit_budget.limiter",
            "audit_budget_unavailable; recording the event",
            exc_info=True,
        )
        return "admitted"


#: Every live budget, so the shutdown drain reaches the ones the app built.
_LIVE: weakref.WeakSet[AuditBudget] = weakref.WeakSet()


def drain_audit_budgets() -> None:
    """Write the pending summary rows of every live :class:`AuditBudget`."""
    for budget in list(_LIVE):
        budget.drain()


_audit.register_drain_hook(drain_audit_budgets)

__all__ = [
    "DEFAULT_BUDGET",
    "FORBIDDEN_BUDGET_FACTOR",
    "GLOBAL_BUDGET_FACTOR",
    "MAX_OVER_MEMO",
    "MAX_PENDING_BURSTS",
    "MAX_SAMPLE_PATHS",
    "OVER_MEMO_SECONDS",
    "AuditBudget",
    "budget_limit",
    "drain_audit_budgets",
    "forbidden_source",
    "global_budget_limit",
]
