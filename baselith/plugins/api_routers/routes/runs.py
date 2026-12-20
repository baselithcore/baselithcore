"""
Run state-history, live-event and control API.

Operator surface over versioned checkpoint snapshots
(:mod:`baselith.core.orchestration.checkpoint_history`): inspect a run's state history,
fetch the full state at a version, and fork a run from any recorded version
into a fresh resumable run (rewind = fork at an earlier version, then resume
via the orchestrator or ``POST /approvals/{run_id}/resume``). Also the run's
structured event feed (``GET /runs/{run_id}/events``, which a client may attach
to at any time) and the operator's stop button (``POST /runs/{run_id}/cancel``).

Mounted only when ``ORCHESTRATOR_CHECKPOINT_ENABLED`` is set (see
``ApiRoutersPlugin.get_routers``); snapshots are only recorded when
``ORCHESTRATOR_CHECKPOINT_HISTORY_ENABLED`` is also set. Protected by the same
admin Basic Auth as the admin router.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from baselith.core.api.pagination import PageParams, page_params, paginated
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.checkpoint_factory import get_default_checkpoint_store
from baselith.core.orchestration.checkpoint_history import (
    fork_run,
    get_state,
    get_state_history,
)
from baselith.core.orchestration.run_events import (
    TERMINAL_EVENT_TYPES,
    get_run_event_stream,
)
from baselith.plugins.api_routers.routes._sse import (
    HEARTBEAT,
    KEEPALIVE_FRAME,
    HeartbeatSource,
    heartbeat_seconds,
)
from baselith.plugins.api_routers.routes.admin import verify_credentials
from baselith.plugins.api_routers.routes.chat import SSEResponse
from baselith.plugins.api_routers.schemas import (
    RunCancelResult,
    RunForked,
    RunHistoryPage,
    RunState,
    problem_responses,
)

logger = get_logger(__name__)

router = APIRouter(
    prefix="/runs",
    tags=["runs"],
    dependencies=[Depends(verify_credentials)],
)


class ForkRequest(BaseModel):
    """Fork a run from the state recorded at ``version``."""

    version: int = Field(ge=1)
    new_run_id: str | None = Field(default=None, max_length=200)


class RunCancelRequest(BaseModel):
    """Optional body of ``POST /runs/{run_id}/cancel``."""

    reason: str | None = Field(
        default=None,
        max_length=500,
        description="Free text recorded in the audit trail and the server log.",
    )


def _require_store() -> Any:
    store = get_default_checkpoint_store()
    if store is None:
        raise HTTPException(
            status_code=503,
            detail="Checkpointing is disabled "
            "(set ORCHESTRATOR_CHECKPOINT_ENABLED=true).",
        )
    return store


@router.get(
    "/{run_id}/history",
    response_model=RunHistoryPage,
    responses=problem_responses(400, 401, 404, 422, 503),
)
async def state_history(
    run_id: str, page: PageParams = Depends(page_params)
) -> dict[str, Any]:
    """Version-ascending snapshot summaries for a run (cursor-paginated).

    Empty history for a known run means snapshots are not being recorded
    (``ORCHESTRATOR_CHECKPOINT_HISTORY_ENABLED`` is off).
    """
    store = _require_store()
    history = await get_state_history(store, run_id)
    if not history and await store.load(run_id) is None:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")
    return {"run_id": run_id, **paginated(history, page, key="history")}


@router.get(
    "/{run_id}/history/{version}",
    response_model=RunState,
    responses=problem_responses(401, 404, 422, 503),
)
async def state_at_version(run_id: str, version: int) -> dict[str, Any]:
    """The full checkpoint state exactly as recorded at ``version``."""
    store = _require_store()
    state = await get_state(store, run_id, version)
    if state is None:
        raise HTTPException(
            status_code=404,
            detail=f"No snapshot for run '{run_id}' at version {version}.",
        )
    # Answer/steps/budget are open values: keep the pre-model wire encoding.
    return jsonable_encoder(state.to_dict())


def _event_frame(event: Any) -> str:
    """One SSE frame for an ``AgentEvent``; its ``id`` becomes the SSE ``id:``."""
    payload = event.model_dump_json()
    return f"id: {event.id}\nevent: {event.type.value}\ndata: {payload}\n\n"


@router.get(
    "/{run_id}/events",
    # Documents the 200 as text/event-stream (a bare StreamingResponse was
    # advertised as application/json).
    response_class=SSEResponse,
    responses=problem_responses(401, 404, 503),
)
async def run_events(run_id: str, request: Request) -> StreamingResponse:
    """Stream a run's structured events as Server-Sent Events, from any moment.

    Frames are ``id: <AgentEvent.id>`` + ``event: <type>`` + ``data:
    <AgentEvent JSON>``; the stream closes after a terminal event (final
    answer, error, or durable approval pause) or as soon as the client
    disconnects. A quiet run gets a ``: keepalive`` comment every
    ``SSE_HEARTBEAT_SECONDS``.

    **Attach at any time.** The run's checkpoint is read first. An unknown
    run answers **404**. A run that already ended or paused answers with its
    outcome as one frame and closes: ``final`` for a completed run, ``error``
    for a failed one (``error: cancelled`` after ``POST /runs/{run_id}/cancel``),
    ``human`` for a run waiting on a reviewer. That frame is rebuilt from the
    checkpoint: its ``id`` is ``synthetic:<run_id>:<status>`` and its data
    carries ``replayed_from_checkpoint: true``. A run that is executing is
    tailed live.

    Events are fan-out only — nothing is stored to rewind — so the progress a
    client missed while it was away (earlier ``tool_call`` / ``tool_result``
    frames) stays available from ``GET /runs/{run_id}/history``, and a
    ``Last-Event-ID`` sent on reconnect is accepted but cannot rewind the feed.
    """
    # Imported here, not at module level: only an attaching client needs it, and
    # the app's startup import budget counts every module a router pulls in.
    from baselith.plugins.api_routers.routes._run_snapshot import snapshot_event

    store = _require_store()
    checkpoint = await store.load(run_id)
    if checkpoint is None:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")
    stream = get_run_event_stream()
    interval = heartbeat_seconds()
    finished = await snapshot_event(checkpoint)

    async def event_frames():
        if finished is not None:
            yield _event_frame(finished)
            return
        # Subscribe, THEN read the checkpoint again: a run that ends between
        # the first read and the subscription would otherwise be waited on
        # forever. A terminal event published after this point is queued.
        async with stream.subscribe(run_id) as subscription:
            latest = await store.load(run_id)
            ended = await snapshot_event(latest) if latest is not None else None
            if ended is not None:
                yield _event_frame(ended)
                return
            reader = HeartbeatSource(subscription, interval)
            try:
                while not await request.is_disconnected():
                    event = await reader.next()
                    if event is HEARTBEAT:
                        yield KEEPALIVE_FRAME
                        continue
                    yield _event_frame(event)
                    if event.type in TERMINAL_EVENT_TYPES:
                        break
            finally:
                await reader.aclose()

    return StreamingResponse(
        event_frames(),
        media_type="text/event-stream",
        # Same pair the chat stream sends: `no-cache` keeps intermediaries from
        # storing a live feed, and `X-Accel-Buffering: no` makes nginx (and the
        # app's own gzip middleware) pass frames through instead of buffering
        # them until the stream ends — without it a run's events reached the
        # subscriber in one burst at termination whenever a proxy sat between.
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _conflict(code: str, message: str) -> HTTPException:
    """A 409 whose problem document carries a stable, distinguishable ``code``."""
    return HTTPException(status_code=409, detail={"code": code, "message": message})


@router.post(
    "/{run_id}/cancel",
    response_model=RunCancelResult,
    responses={
        202: {
            "model": RunCancelResult,
            "description": "The executing task was told to stop "
            "(``cancel_requested``); the run's event stream ends on "
            "``error: cancelled``.",
        },
        **problem_responses(401, 404, 409, 422, 503),
    },
)
async def cancel(
    run_id: str,
    response: Response,
    body: RunCancelRequest | None = None,
    principal: str = Depends(verify_credentials),
) -> dict[str, Any]:
    """Stop a run, wherever it is. Idempotent and audited.

    * **200 ``cancelled``** — the run was paused for approval or orphaned (no
      executor holds it): it is now ``failed`` with ``error: cancelled`` and
      will not be resumed by the recovery sweep.
    * **202 ``cancel_requested``** — the run is executing; its task was told to
      stop (``delivered: local``), or the request was published for the replica
      that executes it (``delivered: broadcast``, Redis run-events bridge on).
      The in-flight model call and async tool calls stop where they await; a
      tool running on a thread finishes and its result is discarded; a remote
      MCP tool is not told to stop. Watch ``GET /runs/{run_id}/events`` for the
      terminal ``error: cancelled``.
    * **200 ``already_finished``** — the run had completed or failed.
    * **404** — no such run. **409** — ``run_executing_elsewhere`` (another
      replica executes it and the cross-replica bridge is off) or
      ``run_changed`` (the run kept changing under the write). **503** — the
      process is shutting down.

    Cancelling a run that was queued for a worker process is not covered: only
    runs executing in an API process (or paused / orphaned in the store) are.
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
    store = _require_store()
    try:
        result = await cancel_run(
            store,
            run_id,
            principal=principal,
            reason=body.reason if body is not None else None,
        )
    except RunNotFoundError as exc:
        raise HTTPException(
            status_code=404, detail=f"Run '{run_id}' not found."
        ) from exc
    except RunExecutingElsewhereError as exc:
        raise _conflict(
            "run_executing_elsewhere",
            f"Run '{run_id}' is executing on another replica and the "
            "cross-replica control channel is off "
            "(BASELITH_RUN_EVENTS_BRIDGE=redis).",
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
        principal,
    )
    return {
        "run_id": result.run_id,
        "status": result.status,
        "delivered": result.delivered,
    }


@router.post(
    "/{run_id}/fork",
    response_model=RunForked,
    responses=problem_responses(401, 404, 422, 503),
)
async def fork(run_id: str, request: ForkRequest) -> dict[str, Any]:
    """Fork a run from its state at a version into a fresh resumable run.

    The fork keeps the recorded steps up to that version, so resuming it
    replays them without re-executing side effects and continues live from
    the fork point.
    """
    store = _require_store()
    forked = await fork_run(store, run_id, request.version, request.new_run_id)
    if forked is None:
        raise HTTPException(
            status_code=404,
            detail=f"No snapshot for run '{run_id}' at version {request.version}.",
        )
    logger.info(
        "run_forked source=%s version=%d fork=%s",
        run_id,
        request.version,
        forked.run_id,
    )
    return {
        "source_run_id": run_id,
        "source_version": request.version,
        "run_id": forked.run_id,
        "status": forked.status,
        "steps": len(forked.steps),
    }
