"""Has the RLS posture been verified, when the startup check could not run?

:func:`baselith.core.db.rls_posture.enforce_rls_posture` refuses a production
boot whose role bypasses row-level security. It cannot do that when the
database does not answer at boot, and it used to say so in one warning and let
the process serve. The window that leaves is real: a pod that starts while the
database is down, then serves for hours, without anyone ever having asked the
database whether its policies apply to the role the pool connects as.

This module keeps the debt visible and pays it:

* :func:`note_posture_check_skipped` records that the check is owed. It is inert
  unless Postgres and ``DB_RLS_ENABLED`` are on and the process runs in
  production, so nothing changes anywhere else.
* :func:`rls_unverified` is what readiness consults: while it is ``True`` the
  pod reports not-ready, so the orchestrator keeps traffic away from a process
  that cannot say its tenant isolation holds.
* :func:`reverify_on_checkout` is called by the pool on a checkout that
  succeeded (the database is demonstrably reachable *now*): it probes on that
  connection and clears the debt only when the posture is sound (or the
  operator accepted a bypass with ``BASELITH_ALLOW_RLS_BYPASS``). It never
  raises and never fails the request that happened to trigger it.

A bypassing posture found at re-probe time does **not** raise from a
checkout: that would turn every request into a 500. It leaves the pod
not-ready and logs the same sentence the boot refusal would have carried.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from baselith.core.db import rls_posture
from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only
    from psycopg import AsyncConnection

logger = get_logger(__name__)

__all__ = [
    "note_posture_check_skipped",
    "reset_rls_verification",
    "reverify_on_checkout",
    "rls_unverified",
]


@dataclass(slots=True)
class _Verification:
    """Whether a posture check that could not run is still owed.

    Attributes:
        unverified: Production, RLS on, and no check has found the posture
            sound since one failed to run.
        reason: Why the boot-time check did not run, for the operator.
        probing: A re-probe is in flight; concurrent checkouts skip theirs.
        next_attempt: ``time.monotonic()`` before which no re-probe starts, so
            a probe that keeps failing is not issued on every checkout.
    """

    unverified: bool = False
    reason: str = ""
    probing: bool = False
    next_attempt: float = 0.0


_STATE = _Verification()

#: Minimum spacing between failed re-probes.
_REPROBE_BACKOFF_SECONDS = 5.0


def rls_unverified() -> bool:
    """Whether the RLS posture is owed a check it could not run.

    ``True`` only in production with ``DB_RLS_ENABLED=true`` after the startup
    check was skipped because the database could not be asked, and until a
    later probe has found the posture sound. Readiness consults it: a pod that
    cannot say its tenant isolation holds is not one to route traffic to.
    """
    return _STATE.unverified


def reset_rls_verification() -> None:
    """Forget any unverified state (tests, and a deliberate re-initialisation)."""
    _STATE.unverified = False
    _STATE.reason = ""
    _STATE.probing = False
    _STATE.next_attempt = 0.0


def note_posture_check_skipped(reason: str) -> None:
    """Record that the startup posture check could not run.

    Inert unless Postgres and ``DB_RLS_ENABLED`` are on and the process runs in
    production: elsewhere an unreachable database at boot is only the warning
    it always was.

    Args:
        reason: Short operator-facing cause (an exception name, ``timeout``).
    """
    from baselith.core.config import get_storage_config
    from baselith.core.utils.runtime_env import is_production_env

    storage = get_storage_config()
    if not getattr(storage, "postgres_enabled", False):
        return
    if not getattr(storage, "db_rls_enabled", False):
        return
    if not is_production_env():
        return
    _STATE.unverified = True
    _STATE.reason = reason
    logger.error(
        "🔒 Row-level-security posture is UNVERIFIED (%s): readiness stays down "
        "until a probe on a live connection finds it sound.",
        reason,
    )


async def reverify_on_checkout(conn: AsyncConnection[object]) -> None:
    """Re-run the posture probe on a live connection while one is owed.

    Called by the pool on a checkout, after the tenant is bound. Costs a bool
    read unless :func:`rls_unverified`. Never raises and never blocks a request
    on its own failure: the verdict only decides readiness.

    Args:
        conn: The connection just checked out. Only catalog reads are issued.
    """
    state = _STATE
    if not state.unverified or state.probing or time.monotonic() < state.next_attempt:
        return
    state.probing = True
    try:
        posture = await rls_posture.probe_rls_posture(conn)
    except Exception as exc:
        state.next_attempt = time.monotonic() + _REPROBE_BACKOFF_SECONDS
        logger.warning(
            "Row-level-security re-probe failed (%s: %s); still unverified.",
            type(exc).__name__,
            exc,
        )
        return
    finally:
        state.probing = False
    rls_posture.log_coverage_gaps(posture)
    problem = rls_posture.describe_rls_bypass(posture)
    if problem is not None and not rls_posture.bypass_accepted():
        state.next_attempt = time.monotonic() + _REPROBE_BACKOFF_SECONDS
        logger.error(
            "🔒 %s Set %s=true to accept the risk.",
            problem,
            rls_posture.ALLOW_BYPASS_ENV,
        )
        return
    state.unverified = False
    logger.info(
        "🔒 Row-level-security posture verified on a live connection "
        "(role %r); the startup check had been skipped (%s).",
        posture.role,
        state.reason,
    )
