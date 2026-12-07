"""The tool-hook registry's memory of which owners may read argument views.

Three answers, three lifetimes:

- **granted** — cached until :meth:`GrantCache.forget` (the plugin lifecycle
  calls it on unload, reload and disable, so reloaded code is re-verified
  before it sees a view again);
- **refused** — cached for :data:`GRANT_REFUSAL_TTL_SECONDS`, so an operator
  who corrects the config or re-signs the plugin is heard without a restart;
- **undecided** (the resolver could not tell: no plugin lookup yet, an
  unknown plugin, a transient failure) — never cached as an answer; the owner
  is asked again at most every :data:`UNDECIDED_RETRY_SECONDS`, so an owner
  that stays undecided does not cost a thread hop on every dispatch.

At most :data:`MAX_TRACKED_OWNERS` refused or undecided owners are tracked;
the oldest are forgotten first. A change of answer for an owner (first
resolution included) is written to the audit trail as a system event.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any, Final

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.hook_decisions import HookArgsGrant

logger = get_logger(__name__)

__all__ = [
    "GRANT_REFUSAL_TTL_SECONDS",
    "MAX_TRACKED_OWNERS",
    "SYSTEM_ACTOR",
    "UNDECIDED_RETRY_SECONDS",
    "GrantCache",
]

#: How long a definitive refusal is remembered before the owner is asked again.
GRANT_REFUSAL_TTL_SECONDS: Final = 60.0
#: Least time between two questions for an owner whose answer was undecided.
UNDECIDED_RETRY_SECONDS: Final = 5.0
#: Most refused-or-undecided owners remembered at once.
MAX_TRACKED_OWNERS: Final = 256
#: Actor of audit records the platform raises on its own behalf.
SYSTEM_ACTOR: Final = "system"

#: Decides whether ``owner`` may receive views: a :class:`HookArgsGrant` or a
#: ``bool`` is definitive, ``None`` means "cannot tell yet".
ArgsGrant = Callable[[str], "HookArgsGrant | bool | None"]


def _safe(owner: str) -> str:
    from baselith.core.utils.logsafe import sanitize_log_value

    return str(sanitize_log_value(owner))


class GrantCache:
    """Per-registry grant answers with their lifetimes (see the module docstring).

    Args:
        args_grant: The resolver; ``None`` grants nobody.
        clock: Monotonic seconds; injectable for tests.
    """

    def __init__(
        self, args_grant: ArgsGrant | None, clock: Callable[[], float] | None = None
    ) -> None:
        self._args_grant = args_grant
        self._clock = clock or time.monotonic
        self._granted: dict[str, HookArgsGrant] = {}
        self._refused: OrderedDict[str, tuple[HookArgsGrant, float]] = OrderedDict()
        self._undecided: OrderedDict[str, float] = OrderedDict()
        self._last: dict[str, bool] = {}
        self._lock = threading.Lock()

    def _cached(self, owner: str, now: float) -> bool | None:
        """The remembered answer, or None when the owner must be asked."""
        with self._lock:
            if owner in self._granted:
                return True
            refused = self._refused.get(owner)
            if refused is not None:
                if now < refused[1]:
                    return False
                del self._refused[owner]
            retry = self._undecided.get(owner)
            if retry is not None and now < retry:
                return False
        return None

    def _trim(self) -> None:
        while len(self._refused) + len(self._undecided) > MAX_TRACKED_OWNERS:
            evicted = (
                self._undecided.popitem(last=False)[0]
                if self._undecided
                else self._refused.popitem(last=False)[0]
            )
            self._last.pop(evicted, None)

    def _remember_undecided(self, owner: str, now: float) -> None:
        with self._lock:
            self._undecided[owner] = now + UNDECIDED_RETRY_SECONDS
            self._undecided.move_to_end(owner)
            self._trim()

    async def granted(self, owner: str) -> bool:
        """Whether ``owner`` may receive views now, asking the resolver if due."""
        now = self._clock()
        cached = self._cached(owner, now)
        if cached is not None:
            return cached
        if self._args_grant is None:
            return False
        try:
            # The default resolver hashes a plugin tree and reads the operator
            # config: blocking I/O, kept off the event loop.
            answer = await asyncio.to_thread(self._args_grant, owner)
        except Exception:
            logger.warning(
                "tool_hook_grant_failed owner=%s", _safe(owner), exc_info=True
            )
            answer = None
        if answer is None:
            self._remember_undecided(owner, now)
            return False
        grant = (
            answer
            if isinstance(answer, HookArgsGrant)
            else HookArgsGrant(bool(answer), "decided by the registry's args_grant")
        )
        with self._lock:
            self._undecided.pop(owner, None)
            if grant.granted:
                self._granted[owner] = grant
                self._refused.pop(owner, None)
            else:
                self._refused[owner] = (grant, now + GRANT_REFUSAL_TTL_SECONDS)
                self._refused.move_to_end(owner)
            changed = self._last.get(owner) is not grant.granted
            self._last[owner] = grant.granted
            self._trim()
        if changed:
            await _audit_grant(owner, grant)
        return grant.granted

    def forget(self, owner: str) -> None:
        """Drop every answer for ``owner``; the next dispatch asks again."""
        with self._lock:
            self._granted.pop(owner, None)
            self._refused.pop(owner, None)
            self._undecided.pop(owner, None)
            self._last.pop(owner, None)

    def tracked(self) -> int:
        """How many owners have a remembered answer (diagnostics, tests)."""
        with self._lock:
            return len(self._granted) + len(self._refused) + len(self._undecided)


async def _audit_grant(owner: str, grant: HookArgsGrant) -> None:
    """Record a resolution of an owner's grant; never raises.

    A system event: whichever request's dispatch happened to resolve the grant
    did not decide it, so the record names the system as the actor and no
    tenant. Built as an :class:`~baselith.core.observability.audit.AuditEvent`
    and handed to ``log_event``, because ``log`` fills an unstated actor and
    tenant from the request-bound identity.
    """
    try:
        from baselith.core.observability.audit import (
            AuditEvent,
            AuditEventType,
            get_audit_logger,
        )

        details: dict[str, Any] = {"reason": grant.reason}
        await get_audit_logger().log_event(
            AuditEvent(
                AuditEventType.TOOL_HOOK_GRANT,
                user_id=SYSTEM_ACTOR,
                tenant_id=None,
                resource=owner,
                action="tool_hooks.args",
                details=details,
                success=grant.granted,
            )
        )
    except Exception:  # pragma: no cover - auditing must never break dispatch
        logger.debug("tool_hook_grant_audit_failed", exc_info=True)
