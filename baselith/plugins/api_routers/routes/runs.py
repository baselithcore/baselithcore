"""
Run state-history, live-event and control API.

Operator surface over runs. ``GET /runs`` lists a tenant's runs and
``GET /runs/{run_id}`` explains one: what it did, how long it took, what it cost and
why it stopped (:mod:`baselith.plugins.api_routers.routes._run_report`).

Over versioned checkpoint snapshots
(:mod:`baselith.core.orchestration.checkpoint_history`): inspect a run's state history,
fetch the full state at a version, and fork a run from any recorded version
into a fresh run that executes nothing until it is resumed (rewind = fork at an
earlier version, then resume via the orchestrator or
``POST /approvals/{run_id}/resume``). Also the run's
structured event feed (``GET /runs/{run_id}/events``, which a client may attach
to at any time) and the operator's stop button (``POST /runs/{run_id}/cancel``).

**The user's own runs.** :data:`owner_router` serves ``GET /agent/runs/{run_id}/events``
and ``POST /agent/runs/{run_id}/cancel``: the same feed and the same cancel for
the user who started the run, behind the credentials the chat surface takes, and
``POST /agent/runs/{run_id}/messages``, which adds that user's words to the run while
it works. An operator has no such route: a message speaks as the user. The
rule is :func:`~baselith.core.orchestration.checkpoint_principal.run_started_by`,
over the principal the server recorded when the run started. Every other case
answers the **404** an unknown id does, so a run id cannot be probed: another
user's run, another tenant's, a run nobody authenticated for, an anonymous
caller, an agent acting for the user on a run it did not start, an administrator
(who has ``/runs``). A credential several people share is one identity: its
holders share its runs. A client learns the id from the ``X-Baselith-Run-Id``
header of ``POST /chat/stream``.

Mounted only when ``ORCHESTRATOR_CHECKPOINT_ENABLED`` is set (see
``ApiRoutersPlugin.get_routers``); snapshots are only recorded when
``ORCHESTRATOR_CHECKPOINT_HISTORY_ENABLED`` is also set. Protected by the same
admin Basic Auth as the admin router.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints

from baselith.core.api.pagination import PageParams, page_params, paginated
from baselith.core.auth.principal import AgentPrincipal, principal_from_user
from baselith.core.auth.scopes import SCOPE_CHAT_READ, SCOPE_CHAT_WRITE
from baselith.core.auth.types import AuthUser
from baselith.core.middleware import require_scope
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.checkpoint_factory import get_default_checkpoint_store
from baselith.core.orchestration.checkpoint_history import (
    fork_run,
    get_state,
    get_state_history,
)
from baselith.core.orchestration.run_events import get_run_event_stream
from baselith.plugins.api_routers.routes._run_report import (
    RunPage,
    RunReport,
    RunStatus,
    TenantQuery,
    audit_fork,
    run_page,
    run_report,
)
from baselith.plugins.api_routers.routes._sse import heartbeat_seconds
from baselith.plugins.api_routers.routes.admin import verify_credentials
from baselith.plugins.api_routers.routes.chat import SSEResponse
from baselith.plugins.api_routers.schemas import (
    RunCancelResult,
    RunForked,
    RunHistoryPage,
    RunMessageAccepted,
    RunState,
    problem_responses,
)

logger = get_logger(__name__)

router = APIRouter(
    prefix="/runs",
    tags=["runs"],
    dependencies=[Depends(verify_credentials)],
)

#: For the user who started a run. No router-level credential: each route names
#: its own scope.
owner_router = APIRouter(prefix="/agent/runs", tags=["runs"])


LastEventId = Annotated[
    str | None,
    Header(
        alias="Last-Event-ID",
        description="The `id` of the last frame the client holds; the feed resumes "
        "after it.",
    ),
]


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


class RunMessageRequest(BaseModel):
    """Body of ``POST /agent/runs/{run_id}/messages``."""

    message: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)
    ] = Field(description="What to tell the agent, in the user's words.")


def require_store() -> Any:
    """The shared checkpoint store, or 503 when checkpointing is off."""
    store = get_default_checkpoint_store()
    if store is None:
        raise HTTPException(
            status_code=503,
            detail="Checkpointing is disabled "
            "(set ORCHESTRATOR_CHECKPOINT_ENABLED=true).",
        )
    return store


@router.get("", response_model=RunPage, responses=problem_responses(400, 401, 422, 503))
async def list_all_runs(
    tenant_id: TenantQuery = None,
    status: RunStatus | None = None,
    page: PageParams = Depends(page_params),
) -> dict[str, Any]:
    """A tenant's runs in any state, newest first (cursor-paginated).

    A run written to between two pages moves to the front, so it can be missed by
    the later page and never repeated in it.
    """
    return await run_page(require_store(), page, tenant_id=tenant_id, status=status)


@router.get(
    "/{run_id}",
    response_model=RunReport,
    responses=problem_responses(400, 401, 404, 422, 503),
)
async def explain(run_id: str, tenant_id: TenantQuery = None) -> dict[str, Any]:
    """What a run did, how long it took, what it cost and why it stopped.

    ``steps`` lists model turns, tool calls and refused calls in the order they
    ended, each with its outcome, duration and error code. The question, the
    answer, arguments, results and retrieved texts are never returned. **404** for
    an unknown run and for another tenant's.
    """
    return await run_report(require_store(), run_id, tenant_id=tenant_id)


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
    store = require_store()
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
    store = require_store()
    state = await get_state(store, run_id, version)
    if state is None:
        raise HTTPException(
            status_code=404,
            detail=f"No snapshot for run '{run_id}' at version {version}.",
        )
    # Answer/steps/budget are open values: keep the pre-model wire encoding.
    return jsonable_encoder(state.to_dict())


@router.get(
    "/{run_id}/events",
    # Documents the 200 as text/event-stream (a bare StreamingResponse was
    # advertised as application/json).
    response_class=SSEResponse,
    responses=problem_responses(401, 404, 503),
)
async def run_events(
    run_id: str, request: Request, last_event_id: LastEventId = None
) -> StreamingResponse:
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

    **Catch up.** With the Redis run-events bridge on, a run's progress frames
    are kept for 24 hours after its last event
    (``BASELITH_RUN_EVENTS_LOG_TTL_SECONDS``): the feed opens with the ones that
    follow ``Last-Event-ID``, or with all of them when the header is absent or
    names an event no longer kept, and goes on live. Their ids are the original
    ones, and so is the outcome's when it is known. Without the bridge the feed
    starts at the moment of attachment.
    """
    # Imported here, not at module level: only an attaching client needs it, and
    # the app's startup import budget counts every module a router pulls in.
    from baselith.plugins.api_routers.routes._run_http import not_found, run_feed

    store = require_store()
    checkpoint = await store.load(run_id)
    if checkpoint is None:
        raise not_found(run_id)
    return await run_feed(
        request,
        store,
        checkpoint,
        get_run_event_stream(),
        heartbeat_seconds(),
        last_event_id=last_event_id,
    )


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

    * **200 ``cancelled``** — the run was paused for approval, orphaned (no
      executor holds it) or a fork never started: it is now ``failed`` with ``error: cancelled`` and
      will not be resumed by the recovery sweep.
    * **202 ``cancel_requested``** — the run is executing; its task was told to
      stop (``delivered: local``), or the process that executes it, another API
      replica or a queue worker, confirmed that it told it to
      (``delivered: broadcast``, Redis run-events bridge on).
      The in-flight model call and async tool calls stop where they await; a
      tool running on a thread finishes and its result is discarded; a remote
      MCP tool is not told to stop. Watch ``GET /runs/{run_id}/events`` for the
      terminal ``error: cancelled``.
    * **200 ``already_finished``** — the run had completed or failed.
    * **404** — no such run. **409** — ``run_executing_elsewhere`` (another
      process executes it and did not confirm the cancel: the bridge is off on one
      of the two sides, or that process is not answering) or ``run_changed`` (the run kept changing under the write). **503** — the
      process is shutting down.

    A run that is still waiting in the queue has no checkpoint yet: **404** until a
    worker takes it. To stop runs without knowing their ids, see ``POST /run-stops``.
    """
    from baselith.plugins.api_routers.routes._run_http import cancel_over_http

    return await cancel_over_http(
        require_store(),
        run_id,
        response,
        principal=principal,
        reason=body.reason if body is not None else None,
        unreachable_hint=", which did not confirm the cancel. The API and the "
        "workers all need BASELITH_RUN_EVENTS_BRIDGE=redis",
    )


@router.post(
    "/{run_id}/fork",
    response_model=RunForked,
    responses=problem_responses(401, 404, 422, 503),
)
async def fork(
    run_id: str, request: ForkRequest, principal: str = Depends(verify_credentials)
) -> dict[str, Any]:
    """Fork a run from its state at a version into a fresh run, not started.

    The fork keeps the recorded steps up to that version, so resuming it
    replays them without re-executing side effects and continues live from
    the fork point. Until then it is ``not_started``: nothing executes, and
    crash recovery leaves it alone. Start it with
    ``POST /approvals/{run_id}/resume``, drop it with
    ``POST /runs/{run_id}/cancel``.
    """
    store = require_store()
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
    await audit_fork(
        principal, forked.run_id, run_id, request.version, forked.tenant_id
    )
    return {
        "source_run_id": run_id,
        "source_version": request.version,
        "run_id": forked.run_id,
        "status": forked.status,
        "steps": len(forked.steps),
    }


def _caller(request: Request, run_id: str) -> AgentPrincipal:
    """The authenticated identity of the request; 404 when there is none.

    Read from what the auth gate attached to the request, as the chat routes do:
    an auth-disabled deployment has no identity, so nobody owns a run there.
    """
    from baselith.plugins.api_routers.routes._run_http import not_found

    user = getattr(request.state, "user", None)
    if not isinstance(user, AuthUser) or not user.is_authenticated:
        raise not_found(run_id)
    return principal_from_user(user)


@owner_router.get(
    "/{run_id}/events",
    dependencies=[Depends(require_scope(SCOPE_CHAT_READ))],
    response_class=SSEResponse,
    responses=problem_responses(401, 403, 404, 429, 503),
)
async def own_run_events(
    run_id: str, request: Request, last_event_id: LastEventId = None
) -> StreamingResponse:
    """Attach to a run you started, at any moment (Server-Sent Events).

    The feed of ``GET /runs/{run_id}/events``: a run that already ended or paused
    answers with its outcome as one frame (``final``, ``error`` or ``human``,
    ``replayed_from_checkpoint: true``) and closes; a run that is executing is
    tailed live until it ends. Where the server keeps recent progress, the feed
    opens with the frames that follow ``Last-Event-ID``, or with all it has when
    the header is absent. ``error`` is a code here, never the text of an exception:
    ``cancelled``, ``budget_exceeded``, ``interrupted_by_shutdown``,
    ``checkpoint_conflict`` or ``failed``.

    Leaving this feed does not stop the run. **404** for a run you did not start.
    """
    from baselith.core.orchestration.checkpoint_principal import run_started_by
    from baselith.plugins.api_routers.routes._run_http import (
        not_found,
        public_event,
        run_feed,
        take_feed_slot,
    )

    caller = _caller(request, run_id)
    store = require_store()
    checkpoint = await store.load(run_id)
    if checkpoint is None or not run_started_by(checkpoint, caller):
        raise not_found(run_id)
    # After the ownership check, so that the 429 of a user with too many feeds
    # open never answers for a run that is not theirs. No await may come between
    # this and `run_feed`, which is what gives the slot back.
    slot = take_feed_slot(caller.tenant_id, caller.user_id)
    return await run_feed(
        request,
        store,
        checkpoint,
        get_run_event_stream(),
        heartbeat_seconds(),
        public_event,
        last_event_id,
        slot,
    )


@owner_router.post(
    "/{run_id}/cancel",
    dependencies=[Depends(require_scope(SCOPE_CHAT_WRITE))],
    response_model=RunCancelResult,
    responses={
        202: {
            "model": RunCancelResult,
            "description": "The executing task was told to stop "
            "(``cancel_requested``); the run's event stream ends on "
            "``error: cancelled``.",
        },
        **problem_responses(401, 403, 404, 409, 422, 429, 503),
    },
)
async def cancel_own_run(
    run_id: str,
    request: Request,
    response: Response,
    body: RunCancelRequest | None = None,
) -> dict[str, Any]:
    """Stop a run you started. Idempotent and audited.

    Answers as ``POST /runs/{run_id}/cancel`` does: **200** ``cancelled`` or
    ``already_finished``, **202** ``cancel_requested``, **409**
    ``run_executing_elsewhere`` or ``run_changed``, **503** while the server is
    shutting down. **404** for a run you did not start.
    """
    from baselith.plugins.api_routers.routes._run_http import cancel_over_http

    caller = _caller(request, run_id)
    return await cancel_over_http(
        require_store(),
        run_id,
        response,
        principal=str(caller.user_id),
        reason=body.reason if body is not None else None,
        auth_method="api_key_or_bearer",
        owner=caller,
    )


@owner_router.post(
    "/{run_id}/messages",
    status_code=202,
    dependencies=[Depends(require_scope(SCOPE_CHAT_WRITE))],
    response_model=RunMessageAccepted,
    responses=problem_responses(401, 403, 404, 409, 422, 429, 503),
)
async def message_own_run(
    run_id: str, body: RunMessageRequest, request: Request
) -> dict[str, Any]:
    """Tell a run you started something while it works.

    The agent reads the message before its next model call, or before it answers;
    the step in progress is not interrupted. **202** means the message is stored with
    the run. ``user_message`` on the run's event stream, with the same
    ``message_id``, means the agent read it; a run that ends without that event did
    not. A run paused for approval reads it once resumed.

    **404** for a run you did not start. **409** ``run_finished`` (ended or being
    cancelled), ``too_many_messages`` (a run takes 20), ``run_executing_elsewhere``
    (the replica executing it did not confirm the message; look for the event
    before sending again) or ``run_changed``. **422** ``message_blocked``: the
    input guardrails refused it. **503** while the server is shutting down.
    """
    from baselith.plugins.api_routers.routes._run_http import message_over_http

    caller = _caller(request, run_id)
    return await message_over_http(require_store(), run_id, body.message, owner=caller)
