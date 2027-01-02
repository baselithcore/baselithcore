"""Add a user's message to a run that has not finished, wherever the run is.

``POST /agent/runs/{run_id}/messages`` is one decision over the run's checkpoint
and this process's registry (:mod:`baselith.core.orchestration.run_control`), the
twin of the one a cancel makes (:mod:`baselith.core.orchestration.run_cancel`):

========================================  ====================================
The run is …                              What happens
========================================  ====================================
unknown, or started by someone else       :class:`RunNotFoundError`
``completed`` / ``failed``, being         :class:`RunFinishedError`
cancelled, or a fork nobody started
``running``, registered in this process   its executor stores the message
``running``, on another replica           sent over the Redis bridge, then
                                          looked for on the checkpoint;
                                          :class:`RunExecutingElsewhereError`
                                          when nobody stored it
``awaiting_approval``, or ``running``     written to the checkpoint, read when
with nobody holding the lease             the run resumes
========================================  ====================================

An accepted message is therefore always a **stored** one. Whether it is read is
the run's business: a loop reads its messages before the next model call and
before it answers (:mod:`baselith.core.orchestration.run_inbox`), and says so with
a ``user_message`` event. A run that never enters such a loop, or that has made its
last model call, ends without reading it.

Only the user who started the run may add to it, by the rule of
:func:`~baselith.core.orchestration.checkpoint_principal.run_started_by`; there is
no operator variant, because a message speaks as that user. The text passes the
input guardrails a chat query passes. It is stored with the run and is neither
logged nor audited; the audit trail records that a message was sent, by whom.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.checkpoint_principal import run_started_by
from baselith.core.orchestration.run_cancel import (
    RunExecutingElsewhereError,
    RunNotFoundError,
    RunNotOwnedError,
)
from baselith.core.orchestration.run_control import get_run_control
from baselith.core.orchestration.run_inbox import (
    MAX_MESSAGE_CHARS,
    MAX_MESSAGES,
    RunFinishedError,
    RunInboxFullError,
    append_entry,
    new_entry,
    stored_messages,
)

if TYPE_CHECKING:
    from baselith.core.auth.principal import AgentPrincipal

logger = get_logger(__name__)

#: Reads a message retries when the checkpoint moves under its write.
_ATTEMPTS = 3

#: Pauses between looks at the checkpoint for a message another replica stores.
_CONFIRM_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8, 1.5)


class RunMessageBlockedError(ValueError):
    """The input guardrails refused the message."""


@dataclass(frozen=True)
class RunMessageResult:
    """An accepted message.

    Attributes:
        run_id: The run.
        message_id: The id its ``user_message`` event will carry.
        run_status: ``running`` or ``awaiting_approval``: whether the run is at
            work, or reads the message once it resumes.
    """

    run_id: str
    message_id: str
    run_status: str


async def send_run_message(
    store: Any,
    run_id: str,
    text: str,
    *,
    owner: AgentPrincipal,
    auth_method: str = "api_key_or_bearer",
) -> RunMessageResult:
    """Add ``text`` to ``run_id`` (see the module table for each state).

    Args:
        store: The shared checkpoint store.
        run_id: The run.
        text: The message, 1 to :data:`~baselith.core.orchestration.run_inbox.
            MAX_MESSAGE_CHARS` characters.
        owner: The authenticated identity asking; it must have started the run.
        auth_method: How ``owner`` authenticated (audit trail).

    Raises:
        ValueError: The text is empty or too long.
        RunNotFoundError: No such run, or ``owner`` did not start it.
        RunFinishedError: The run ended or is being cancelled.
        RunInboxFullError: The run holds as many messages as it takes.
        RunMessageBlockedError: The input guardrails refused the text.
        RunExecutingElsewhereError: The run is live on another replica that did
            not store the message in time.
        CheckpointConflictError: The checkpoint kept changing under the write.
    """
    text = text.strip()
    if not text or len(text) > MAX_MESSAGE_CHARS:
        raise ValueError(f"a message has 1 to {MAX_MESSAGE_CHARS} characters")
    entry = new_entry(uuid.uuid4().hex, text)
    details: dict[str, Any] = {
        "auth_method": auth_method,
        "message_id": entry["id"],
        "characters": len(text),
    }
    if owner.client_id:
        details["client_id"] = owner.client_id
    tenant_id: str | None = None
    try:
        checkpoint = await _owned(store, run_id, owner)
        tenant_id = checkpoint.tenant_id
        # Before the guardrails, which can cost a model call.
        _refuse_unreadable(checkpoint)
        await _guard(text)
        for attempt in range(_ATTEMPTS):
            try:
                status = await _deliver(store, checkpoint, entry)
                break
            except CheckpointConflictError:
                if attempt + 1 >= _ATTEMPTS:
                    raise
            checkpoint = await _owned(store, run_id, owner)
            _refuse_unreadable(checkpoint)
    except Exception as exc:
        details["outcome"] = type(exc).__name__
        await _audit(run_id, tenant_id, owner, details, success=False)
        raise
    details["outcome"] = "accepted"
    await _audit(run_id, tenant_id, owner, details, success=True)
    return RunMessageResult(run_id, entry["id"], status)


async def _owned(store: Any, run_id: str, owner: AgentPrincipal) -> Any:
    """The run's checkpoint, or the error that says nothing about it."""
    checkpoint = await store.load(run_id)
    if checkpoint is None:
        raise RunNotFoundError(run_id)
    if not run_started_by(checkpoint, owner):
        raise RunNotOwnedError(run_id)
    return checkpoint


def _refuse_unreadable(checkpoint: Any, *, stored: bool = False) -> None:
    """Raise for a run that ended, or whose inbox is full unless ``stored`` in it."""
    from baselith.core.orchestration.checkpoint import RESUMABLE_STATUSES

    if checkpoint.status not in RESUMABLE_STATUSES:
        raise RunFinishedError(checkpoint.run_id)
    if not stored and len(stored_messages(checkpoint)) >= MAX_MESSAGES:
        raise RunInboxFullError(checkpoint.run_id)


async def _guard(text: str) -> None:
    """Hold ``text`` to what a chat query is held to."""
    from baselith.core.orchestration.guard_pipeline import guard_input_async

    blocked = await guard_input_async(text)
    if blocked is not None:
        raise RunMessageBlockedError(str(blocked.get("response") or "blocked"))


async def _deliver(store: Any, checkpoint: Any, entry: dict[str, Any]) -> str:
    """Store ``entry`` through whoever may write the run; its status then."""
    from baselith.core.orchestration.checkpoint import STATUS_AWAITING_APPROVAL
    from baselith.core.orchestration.checkpoint_lease import (
        lease_is_live,
        supports_leases,
    )

    run_id: str = checkpoint.run_id
    if await get_run_control().add_message(run_id, entry):
        return str(checkpoint.status)
    if lease_is_live(checkpoint) or not (
        checkpoint.status == STATUS_AWAITING_APPROVAL or supports_leases(store)
    ):
        return await _hand_over(store, run_id, entry)
    # Paused for approval, or an orphan the recovery sweep has not met yet: the
    # attempt that resumes the run loads the message with it. If one claims the
    # run first, the version moves and this write is retried from a fresh read.
    append_entry(checkpoint, entry)
    await store.save(checkpoint)
    return str(checkpoint.status)


async def _hand_over(store: Any, run_id: str, entry: dict[str, Any]) -> str:
    """Send ``entry`` to the replica executing the run and wait until it is stored."""
    from baselith.core.orchestration.checkpoint import STATUS_RUNNING
    from baselith.core.orchestration.run_events_bridge import get_active_bridge

    bridge = get_active_bridge()
    if bridge is None or not await bridge.publish_message(
        run_id, entry["id"], entry["text"]
    ):
        raise RunExecutingElsewhereError(run_id)
    for delay in _CONFIRM_DELAYS:
        await asyncio.sleep(delay)
        checkpoint = await store.load(run_id)
        if checkpoint is None:
            raise RunNotFoundError(run_id)
        stored = next(
            (
                known
                for known in stored_messages(checkpoint)
                if known["id"] == entry["id"]
            ),
            None,
        )
        if stored is not None and stored.get("read_at") is not None:
            return STATUS_RUNNING
        _refuse_unreadable(checkpoint, stored=stored is not None)
        if stored is not None:
            return str(checkpoint.status)
    raise RunExecutingElsewhereError(run_id)


async def receive_message(run_id: str, message: dict[str, Any]) -> None:
    """Store a message another replica handed over; its sender watches the store."""
    message_id, text = message.get("id"), message.get("text")
    if (
        not isinstance(message_id, str)
        or not isinstance(text, str)
        or not 0 < len(text) <= MAX_MESSAGE_CHARS
    ):
        logger.warning("run_control_malformed_message", extra={"run_id": run_id})
        return
    try:
        await get_run_control().add_message(run_id, new_entry(message_id, text))
    except Exception as exc:
        logger.warning(
            "run_message_not_stored",
            extra={"run_id": run_id, "error": type(exc).__name__},
        )


async def _audit(
    run_id: str,
    tenant_id: str | None,
    owner: AgentPrincipal,
    details: dict[str, Any],
    *,
    success: bool,
) -> None:
    """Record the request on the audit trail; never fails it."""
    try:
        from baselith.core.observability.audit import AuditEventType, get_audit_logger

        await get_audit_logger().log(
            AuditEventType.RUN_MESSAGE,
            user_id=owner.user_id,
            resource=run_id,
            action="message",
            tenant_id=tenant_id,
            details={"run_id": run_id, **details},
            success=success,
        )
    except Exception:  # pragma: no cover - observability must not lose a message
        logger.warning("run_message_audit_failed run=%s", run_id, exc_info=True)


__all__ = [
    "RunExecutingElsewhereError",
    "RunFinishedError",
    "RunInboxFullError",
    "RunMessageBlockedError",
    "RunMessageResult",
    "RunNotFoundError",
    "receive_message",
    "send_run_message",
]
