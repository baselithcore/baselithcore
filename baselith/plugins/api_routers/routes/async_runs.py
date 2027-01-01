"""Async agent-run API: submit a run, poll its status.

``POST /agent/async`` enqueues one agent request on the task queue and
returns a ``task_id`` immediately; ``GET /agent/status/{task_id}`` polls
the TaskTracker. Terminal webhooks (``agent.completed`` / ``agent.failed``)
are emitted by the job itself, so subscribers need not poll at all. Queue
infrastructure being down surfaces as 503, never a hang.

The status record holds the answer, so it is read by whoever queued the run and
by nobody else, under the rule of ``/agent/runs/{run_id}``: a colleague, an
administrator, an agent polling a run its client did not queue and a run that
recorded nobody all get the 404 of an unknown id.
The queue and tracker are synchronous Redis clients, so both calls run in a
worker thread (``asyncio.to_thread`` copies the request's context, tenant
included) instead of blocking the event loop.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from baselith.core.api.versioning import V1_PREFIX, api_v1_enabled
from baselith.core.auth.principal import AgentPrincipal, principal_from_user
from baselith.core.auth.scopes import SCOPE_CHAT_READ, SCOPE_CHAT_WRITE
from baselith.core.auth.types import AuthUser
from baselith.core.context import get_current_tenant_id
from baselith.core.middleware import require_scope
from baselith.core.middleware import require_user as require_user
from baselith.core.models.chat import MAX_ID_LENGTH
from baselith.core.observability.logging import get_logger
from baselith.plugins.api_routers.schemas import (
    AsyncRunAccepted,
    AsyncRunStatus,
    problem_responses,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/agent")


class AsyncRunRequest(BaseModel):
    """Submission payload for an async agent run."""

    query: str = Field(..., min_length=1, max_length=8000)
    conversation_id: str | None = Field(default=None, max_length=MAX_ID_LENGTH)


def _enqueue(query: str, conversation_id: str | None) -> str:
    from baselith.core.task_queue.jobs.agent_run import run_agent_task
    from baselith.core.task_queue.scheduler import enqueue_task

    return enqueue_task(run_agent_task, query, conversation_id=conversation_id)


def _tracker():
    from baselith.core.task_queue.status import get_task_tracker

    return get_task_tracker()


def _caller(request: Request) -> AgentPrincipal | None:
    """Who is asking, or ``None`` where the deployment authenticates nobody."""
    user = getattr(request.state, "user", None)
    return principal_from_user(user) if isinstance(user, AuthUser) else None


def status_path(task_id: str, root_path: str = "") -> str:
    """Where a run's status is polled: the versioned path when ``/v1`` is on.

    Args:
        task_id: The queued task.
        root_path: The ASGI ``root_path`` the app is mounted under (behind a
            path-prefixing proxy), so the URL resolves from the client.
    """
    base = V1_PREFIX if api_v1_enabled() else ""
    return f"{root_path}{base}/agent/status/{task_id}"


@router.post(
    "/async",
    status_code=202,
    dependencies=[Depends(require_scope(SCOPE_CHAT_WRITE))],
    response_model=AsyncRunAccepted,
    responses=problem_responses(401, 403, 422, 429, 503),
)
async def submit_async_run(
    req: AsyncRunRequest, request: Request, response: Response
) -> dict:
    """Enqueue an agent run; returns the task id to poll (or subscribe).

    ``202 Accepted`` with the poll URL both in the body (``status_url``) and in
    the ``Location`` header.
    """
    try:
        task_id = await asyncio.to_thread(_enqueue, req.query, req.conversation_id)
    except Exception as exc:
        from baselith.core.task_queue.admission import (
            REASON_TENANT_BUSY,
            TaskAdmissionError,
        )

        if isinstance(exc, TaskAdmissionError):
            # Refused at the door by TASK_QUEUE_MAX_QUEUE_DEPTH / _MAX_TENANT_INFLIGHT:
            # capacity (503) or fairness (429), either way retryable.
            raise HTTPException(
                status_code=429 if exc.reason == REASON_TENANT_BUSY else 503,
                detail=str(exc),
                headers={"Retry-After": str(exc.retry_after)},
            ) from exc
        logger.warning("async_run_enqueue_failed error=%s", exc)
        raise HTTPException(status_code=503, detail="task queue unavailable") from exc
    url = status_path(task_id, str(request.scope.get("root_path") or ""))
    response.headers["Location"] = url
    return {"task_id": task_id, "status_url": url}


@router.get(
    "/status/{task_id}",
    dependencies=[Depends(require_scope(SCOPE_CHAT_READ))],
    response_model=AsyncRunStatus,
    # A tracker record carries ``result``/``error`` only once they exist.
    response_model_exclude_unset=True,
    responses=problem_responses(401, 403, 404, 503),
)
async def async_run_status(task_id: str, request: Request) -> dict:
    """Current TaskTracker record for a run you queued.

    404 when the id is unknown *or* the run is somebody else's, in your tenant or
    in another — deliberately indistinguishable.
    """
    tenant_id = get_current_tenant_id()
    caller = _caller(request)

    def _read() -> dict | None:
        return _tracker().get_status_for_caller(task_id, tenant_id, caller)

    try:
        status = await asyncio.to_thread(_read)
    except Exception as exc:
        logger.warning("async_run_status_failed error=%s", exc)
        raise HTTPException(status_code=503, detail="task tracker unavailable") from exc
    if status is None:
        raise HTTPException(status_code=404, detail="unknown task id")
    return status


__all__ = ["router"]
