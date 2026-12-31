"""Task re-subscription and push-notification handlers for the A2A server.

These methods were declared in :class:`~baselith.core.a2a.protocol.A2AMethod` but had
no server handlers, so conformant peers got a generic ``method_not_found``
instead of the spec-shaped answer:

* ``tasks/resubscribe`` — re-attach to an existing task's event stream. This
  server processes messages to completion, so a resubscribe replays the
  current snapshot followed by a terminal ``status-update`` (``final: true``)
  — exactly the tail a reconnecting client needs. Unknown task ids get the
  spec's ``TaskNotFoundError`` (-32001).
  A ``submitted``/``working`` task silent past the server's
  ``orphan_timeout_seconds`` is failed first (see
  :mod:`baselith.core.a2a.task_orphans`), so the final event is terminal.
* ``tasks/pushNotification/set`` / ``get`` — this agent does not deliver
  push notifications (the agent card advertises ``pushNotifications: false``),
  so both answer the spec's ``PushNotificationNotSupportedError`` (-32003)
  rather than ``method_not_found``.

Kept out of ``server.py`` to respect the module size cap.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from baselith.core.a2a.protocol import JSONRPCError, JSONRPCRequest, JSONRPCResponse
from baselith.core.a2a.types import Message
from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.a2a.server import A2AServer
    from baselith.core.a2a.types import Task

logger = get_logger(__name__)


async def _reap(server: A2AServer, task: Task) -> Task:
    """Fail an orphaned task before a re-attaching client sees it.

    A resubscribe to a task a crash left ``working`` would otherwise report a
    ``final`` event carrying a non-terminal state, forever.
    """
    from baselith.core.a2a.task_orphans import reap_if_orphaned

    timeout = getattr(server, "orphan_timeout_seconds", None)
    return await reap_if_orphaned(server.task_store, task, timeout)


def push_notification_unsupported(request: JSONRPCRequest) -> JSONRPCResponse:
    """Answer a push-notification method with the spec error (-32003)."""
    return JSONRPCResponse.failure(
        request.id, JSONRPCError.push_notification_not_supported()
    )


async def stream_message(
    server: A2AServer, request: JSONRPCRequest
) -> AsyncIterator[dict[str, Any]]:
    """Streaming ``message/stream``: the task snapshot, then a terminal update.

    ``handle_message`` runs to completion, then the result is surfaced as a
    spec-shaped event sequence: the task object, followed by a ``status-update``
    event carrying the final state. Conformant peers read events until
    ``final: true``.
    """
    params = request.params or {}

    message_data = params.get("message")
    if not message_data:
        yield JSONRPCResponse.failure(
            request.id, JSONRPCError.invalid_params("Missing 'message' in params")
        ).to_dict()
        return
    try:
        message = Message.from_dict(message_data)
    except (KeyError, ValueError) as e:
        yield JSONRPCResponse.failure(
            request.id,
            JSONRPCError.invalid_params(f"Invalid message format: {e}"),
        ).to_dict()
        return

    metadata = params.get("metadata")

    try:
        context_id = await server.resolve_context(message, params)
        if isinstance(context_id, JSONRPCError):
            yield JSONRPCResponse.failure(request.id, context_id).to_dict()
            return
        task = await server.handle_message(message, context_id, metadata)
        await server.task_store.save(task)
    except Exception as e:
        logger.exception(f"Error processing streamed message: {e}")
        yield JSONRPCResponse.failure(
            request.id, JSONRPCError.internal_error()
        ).to_dict()
        return

    # Event 1: the task snapshot.
    yield JSONRPCResponse.success(request.id, task.to_dict()).to_dict()
    # Event 2 (terminal): status-update with final=true.
    yield JSONRPCResponse.success(
        request.id,
        {
            "kind": "status-update",
            "taskId": task.id,
            "contextId": task.contextId,
            "status": task.status.to_dict(),
            "final": True,
        },
    ).to_dict()


async def handle_tasks_resubscribe(
    server: A2AServer, request: JSONRPCRequest
) -> JSONRPCResponse:
    """Non-streaming ``tasks/resubscribe``: return the current task snapshot."""
    params = request.params or {}
    task_id = params.get("id")
    if not task_id:
        return JSONRPCResponse.failure(
            request.id, JSONRPCError.invalid_params("Missing 'id' in params")
        )
    task = await server.task_store.get(task_id)
    if task is None:
        return JSONRPCResponse.failure(request.id, JSONRPCError.task_not_found(task_id))
    task = await _reap(server, task)
    return JSONRPCResponse.success(request.id, task.to_dict())


async def stream_tasks_resubscribe(
    server: A2AServer, request: JSONRPCRequest
) -> AsyncIterator[dict[str, Any]]:
    """Streaming ``tasks/resubscribe``: snapshot + terminal status-update.

    Mirrors the ``message/stream`` event shape so a client can reuse one
    stream consumer for both methods: the task object first, then a
    ``status-update`` event with ``final: true``.
    """
    params = request.params or {}
    task_id = params.get("id")
    if not task_id:
        yield JSONRPCResponse.failure(
            request.id, JSONRPCError.invalid_params("Missing 'id' in params")
        ).to_dict()
        return
    task = await server.task_store.get(task_id)
    if task is None:
        yield JSONRPCResponse.failure(
            request.id, JSONRPCError.task_not_found(task_id)
        ).to_dict()
        return
    task = await _reap(server, task)

    yield JSONRPCResponse.success(request.id, task.to_dict()).to_dict()
    yield JSONRPCResponse.success(
        request.id,
        {
            "kind": "status-update",
            "taskId": task.id,
            "contextId": task.contextId,
            "status": task.status.to_dict(),
            "final": True,
        },
    ).to_dict()


__all__ = [
    "handle_tasks_resubscribe",
    "push_notification_unsupported",
    "stream_message",
    "stream_tasks_resubscribe",
]
