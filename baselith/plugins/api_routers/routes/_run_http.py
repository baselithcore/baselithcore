"""What the operator's run routes and the end user's run routes share.

``/runs/{run_id}/...`` (admin) and ``/agent/runs/{run_id}/...`` (the user who
started the run) differ in who may ask and in what an error may say. How a run's
events are framed, and how a cancel outcome becomes an HTTP answer, is the same.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

from fastapi import HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from baselith.core.api.events import AgentEvent, EventType
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.run_event_log import RunReplay
from baselith.core.orchestration.run_events import TERMINAL_EVENT_TYPES
from baselith.core.orchestration.run_events_bridge import get_run_event_log
from baselith.plugins.api_routers.routes._run_snapshot import snapshot_event
from baselith.plugins.api_routers.routes._sse import (
    HEARTBEAT,
    KEEPALIVE_FRAME,
    HeartbeatSource,
)

logger = get_logger(__name__)

#: Failure codes the runtime itself writes; any other ``error`` is the text of
#: an exception, which can carry provider URLs, SQL or file paths.
_PUBLIC_ERRORS = frozenset(
    {"cancelled", "interrupted_by_shutdown", "checkpoint_conflict"}
)
_BUDGET_ERROR = "budget_exceeded"


def event_frame(event: AgentEvent) -> str:
    """One SSE frame for an ``AgentEvent``; its ``id`` becomes the SSE ``id:``."""
    payload = event.model_dump_json()
    return f"id: {event.id}\nevent: {event.type.value}\ndata: {payload}\n\n"


def public_event(event: AgentEvent) -> AgentEvent:
    """``event`` as an end user may see it: an error is a code, never its text."""
    if event.type is not EventType.ERROR:
        return event
    error = event.data.get("error")
    if error in _PUBLIC_ERRORS:
        return event
    is_budget = isinstance(error, str) and error.startswith(f"{_BUDGET_ERROR}:")
    code = _BUDGET_ERROR if is_budget else "failed"
    return event.model_copy(
        update={"data": {**event.data, "error": code}, "content": None}
    )


async def _outcome(store: Any, run_id: str) -> tuple[bool, AgentEvent | None]:
    """``(exists, terminal event)`` of the run as the store has it now."""
    checkpoint = await store.load(run_id)
    if checkpoint is None:
        return False, None
    return True, await snapshot_event(checkpoint)


async def _frames(
    request: Request,
    store: Any,
    run_id: str,
    finished: AgentEvent | None,
    stream: Any,
    interval: float,
    project: Callable[[AgentEvent], AgentEvent],
    replay: RunReplay,
) -> AsyncIterator[str]:
    """The feed's SSE frames: missed progress, then the outcome or the live tail."""

    async def catch_up() -> list[str]:
        """Frames of the logged progress not sent yet."""
        return [event_frame(project(event)) for event in await replay.missed()]

    async def conclude(rebuilt: AgentEvent) -> list[str]:
        """The last frames of a run whose end was read from the checkpoint."""
        frames = await catch_up()
        return [*frames, event_frame(project(replay.identified(rebuilt)))]

    if finished is not None:
        for frame in await conclude(finished):
            yield frame
        return
    # Subscribe, THEN read the log and the checkpoint again: what happens between
    # the first read and the subscription would otherwise be lost, and a run that
    # ended there waited on forever. Anything published after this point is queued.
    async with stream.subscribe(run_id) as subscription:
        _, ended = await _outcome(store, run_id)
        for frame in await (catch_up() if ended is None else conclude(ended)):
            yield frame
        if ended is not None:
            return
        reader = HeartbeatSource(subscription, interval)
        try:
            while not await request.is_disconnected():
                event = await reader.next()
                if event is not HEARTBEAT:
                    if replay.sent(event):
                        continue
                    # What the log holds up to this event goes first. The live
                    # channel can have lost some of it, and a client that left
                    # holding this event would never ask for them.
                    for frame in await catch_up():
                        yield frame
                    ends = event.type in TERMINAL_EVENT_TYPES
                    if ends or replay.fresh(event):
                        yield event_frame(project(event))
                    if ends:
                        return
                    continue
                # A quiet interval. The end of a run executing on another
                # replica never arrives here without the Redis bridge, so ask
                # the store before waiting again; and events the bridge lost
                # while it was reconnecting are in the log.
                try:
                    exists, ended = await _outcome(store, run_id)
                except Exception as exc:
                    logger.warning(
                        "run_feed_recheck_failed run=%s error=%s", run_id, exc
                    )
                    exists, ended = True, None
                missed = await (catch_up() if ended is None else conclude(ended))
                for frame in missed:
                    yield frame
                if ended is not None or not exists:
                    return
                if not missed:
                    yield KEEPALIVE_FRAME
        finally:
            await reader.aclose()


async def run_feed(
    request: Request,
    store: Any,
    checkpoint: Any,
    stream: Any,
    interval: float,
    project: Callable[[AgentEvent], AgentEvent] = lambda event: event,
    last_event_id: str | None = None,
) -> StreamingResponse:
    """The SSE response that attaches to ``checkpoint``'s run.

    Args:
        request: The attaching request (its disconnect ends the feed).
        store: The shared checkpoint store.
        checkpoint: The run, already loaded and authorized.
        stream: The process-wide run-event stream.
        interval: Seconds of silence before a keepalive.
        project: What each event looks like to this audience.
        last_event_id: The last event the client holds (``Last-Event-ID``).
    """
    # Before the response starts: a snapshot that fails is a 500, not a 200 that
    # breaks off.
    finished = await snapshot_event(checkpoint)
    run_id = checkpoint.run_id
    replay = RunReplay(get_run_event_log(), run_id, last_event_id)
    return StreamingResponse(
        _frames(request, store, run_id, finished, stream, interval, project, replay),
        media_type="text/event-stream",
        # Same pair the chat stream sends: `no-cache` keeps intermediaries from
        # storing a live feed, and `X-Accel-Buffering: no` makes nginx (and the
        # app's own gzip middleware) pass frames through instead of buffering
        # them until the stream ends — without it a run's events reached the
        # subscriber in one burst at termination whenever a proxy sat between.
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _conflict(code: str, message: str, status: int = 409) -> HTTPException:
    """A 409 whose problem document carries a stable, distinguishable ``code``."""
    return HTTPException(status_code=status, detail={"code": code, "message": message})


async def cancel_over_http(
    store: Any,
    run_id: str,
    response: Response,
    *,
    unreachable_hint: str = "",
    **request: Any,
) -> dict[str, Any]:
    """Run :func:`~baselith.core.orchestration.run_cancel.cancel_run` for a route.

    Args:
        store: The shared checkpoint store.
        run_id: The run to stop.
        response: The route's response (its status becomes 202 for a signal).
        unreachable_hint: Appended to the message of a run executing elsewhere;
            the operator's route names the setting that fixes it.
        **request: ``principal``, ``reason``, ``auth_method`` and ``owner``.

    Raises:
        HTTPException: 404, 409 or 503 (see the routes).
    """
    from baselith.core.lifecycle.drain import is_draining
    from baselith.core.orchestration.run_cancel import (
        RunExecutingElsewhereError,
        RunNotFoundError,
        cancel_run,
    )

    if is_draining():
        raise HTTPException(
            status_code=503,
            detail="The server is shutting down; its runs are being handed over, "
            "not cancelled.",
        )
    try:
        result = await cancel_run(store, run_id, **request)
    except RunNotFoundError as exc:
        raise not_found(run_id) from exc
    except RunExecutingElsewhereError as exc:
        raise _conflict(
            "run_executing_elsewhere",
            f"Run '{run_id}' is executing on another replica{unreachable_hint}.",
        ) from exc
    except CheckpointConflictError as exc:
        raise _conflict(
            "run_changed",
            f"Run '{run_id}' changed while it was being cancelled; read it again.",
        ) from exc
    if result.status == "cancel_requested":
        response.status_code = 202
    logger.info(
        "run_cancel run=%s status=%s delivered=%s principal=%s",
        run_id,
        result.status,
        result.delivered,
        request.get("principal"),
    )
    return {
        "run_id": result.run_id,
        "status": result.status,
        "delivered": result.delivered,
    }


async def message_over_http(
    store: Any, run_id: str, text: str, *, owner: Any
) -> dict[str, Any]:
    """Run :func:`~baselith.core.orchestration.run_messages.send_run_message` for a route.

    Raises:
        HTTPException: 404, 409, 422 or 503 (see the route).
    """
    from baselith.core.lifecycle.drain import is_draining
    from baselith.core.orchestration.run_messages import (
        RunExecutingElsewhereError,
        RunFinishedError,
        RunInboxFullError,
        RunMessageBlockedError,
        RunNotFoundError,
        send_run_message,
    )

    if is_draining():
        raise HTTPException(
            status_code=503,
            detail="The server is shutting down; its runs are being handed over. "
            "Send the message again.",
        )
    try:
        result = await send_run_message(store, run_id, text, owner=owner)
    except RunNotFoundError as exc:
        raise not_found(run_id) from exc
    except RunFinishedError as exc:
        raise _conflict(
            "run_finished", f"Run '{run_id}' has ended or is being cancelled."
        ) from exc
    except RunInboxFullError as exc:
        raise _conflict(
            "too_many_messages", f"Run '{run_id}' takes no more messages."
        ) from exc
    except RunMessageBlockedError as exc:
        raise _conflict("message_blocked", str(exc), status=422) from exc
    except RunExecutingElsewhereError as exc:
        raise _conflict(
            "run_executing_elsewhere",
            f"Run '{run_id}' is executing on another replica, which did not confirm "
            "the message.",
        ) from exc
    except CheckpointConflictError as exc:
        raise _conflict(
            "run_changed",
            f"Run '{run_id}' changed while the message was being added; send it again.",
        ) from exc
    return {
        "run_id": result.run_id,
        "message_id": result.message_id,
        "run_status": result.run_status,
    }


def not_found(run_id: str) -> HTTPException:
    """The one 404 of these routes: unknown and not-yours read the same."""
    return HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")


__all__ = [
    "cancel_over_http",
    "event_frame",
    "message_over_http",
    "not_found",
    "public_event",
    "run_feed",
]
