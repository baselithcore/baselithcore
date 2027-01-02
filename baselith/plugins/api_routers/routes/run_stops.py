"""Stop every run of the deployment, of a tenant or of an agent.

``POST /run-stops`` puts a stop in force, ``GET /run-stops`` lists them and
``DELETE /run-stops/{stop_id}`` lifts one. What a stop does, and what its
confirmation is worth, is in :mod:`baselith.core.orchestration.run_stops`.

**Who.** An admin API key or bearer token, never an anonymous caller or an agent
acting for somebody. The credential's tenant is the limit: an administrator of
the platform tenant may stop anything, one of any other tenant only that tenant's
runs, without seeing a stop that is not about it. What the platform set for a tenant
its administrator sees, without reason or author, and can neither lift nor replace:
their own stop of the same scope is another one, and both hold.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StringConstraints

from baselith.core.auth.platform import is_platform_user
from baselith.core.auth.types import AuthUser
from baselith.core.middleware import require_admin
from baselith.core.middleware.platform_guard import require_platform_user
from baselith.core.observability.logging import get_logger
from baselith.plugins.api_routers.schemas import problem_responses

logger = get_logger(__name__)

router = APIRouter(
    prefix="/run-stops", tags=["runs"], dependencies=[Depends(require_admin)]
)

_Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]

#: Run ids named in a refusal; the count is always given.
_MAX_NAMED_RUNS = 10


class RunStopRequest(BaseModel):
    """Body of ``POST /run-stops``."""

    scope: Literal["global", "tenant", "agent"] = Field(
        description="What to stop. Always explicit: an empty body stops nothing."
    )
    tenant_id: _Name | None = Field(
        default=None,
        description="With ``tenant``, the tenant (yours when omitted). With "
        "``agent``, only that tenant's runs of the agent; an administrator of the "
        "platform tenant who omits it stops the agent for every tenant.",
    )
    agent: _Name | None = Field(
        default=None,
        description="With ``agent``: the intent, the plugin or the agent name. A "
        "run in which that agent works is stopped whole.",
    )
    reason: str | None = Field(
        default=None,
        max_length=500,
        description="Free text for the audit trail and the list of stops. Never "
        "shown to the users whose runs stop.",
    )


class RunStopState(BaseModel):
    """A stop in force."""

    stop_id: str = Field(
        description="The same for the same scope set by the same side."
    )
    tenant_id: str | None
    agent: str | None
    reason: str | None
    created_by: str | None
    set_by_platform: bool = Field(
        description="Only the platform lifts or replaces it. Another tenant's "
        "administrator does not read its reason and author."
    )
    created_at: float = Field(description="Unix seconds.")


class RunStopSet(RunStopState):
    """``POST /run-stops``: the stop, and who confirmed it."""

    confirmed_processes: int = Field(
        description="Processes that answered that they hold the stop: all those "
        "connected to the run-control channel."
    )


class RunStopList(BaseModel):
    """``GET /run-stops``."""

    stops: list[RunStopState]


def _admin(request: Request) -> AuthUser:
    """The authenticated administrator; 403 when the gate left no identity."""
    user = getattr(request.state, "user", None)
    if not isinstance(user, AuthUser):
        raise HTTPException(status_code=403, detail="An admin identity is required.")
    return user


def _scope(body: RunStopRequest, user: AuthUser) -> tuple[str | None, str | None]:
    """``(tenant_id, agent)`` the request names, if ``user`` may stop it.

    Raises:
        HTTPException: 403 beyond the caller's tenant, 422 for a body whose fields
            do not belong to its scope.
    """
    if (body.agent is not None) != (body.scope == "agent") or (
        body.scope == "global" and body.tenant_id is not None
    ):
        raise HTTPException(
            status_code=422,
            detail="'agent' goes with scope 'agent', and only with it; scope "
            "'global' takes no 'tenant_id'.",
        )
    if body.scope == "global":
        require_platform_user(user, "a global stop")
        return None, None
    tenant_id = body.tenant_id
    if not is_platform_user(user):
        if tenant_id is not None and tenant_id != user.tenant_id:
            require_platform_user(user, "a stop outside your tenant")
        return user.tenant_id, body.agent
    if body.scope == "tenant":
        tenant_id = tenant_id or user.tenant_id
    return tenant_id, body.agent


def _state(stop: Any, user: AuthUser) -> dict[str, Any]:
    """The stop as ``user`` may read it."""
    told = not stop.by_platform or is_platform_user(user)
    return {
        "stop_id": stop.stop_id,
        "tenant_id": stop.tenant_id,
        "agent": stop.agent,
        "reason": stop.reason if told else None,
        "created_by": stop.created_by if told else None,
        "set_by_platform": stop.by_platform,
        "created_at": stop.created_at,
    }


def _problem(exc: Exception) -> HTTPException:
    """The refusal for a stop that could not be read or written."""
    from baselith.core.orchestration.run_stops import StopChannelOffError

    if isinstance(exc, StopChannelOffError):
        return HTTPException(
            status_code=409,
            detail={
                "code": "stop_channel_off",
                "message": "Nothing was changed: this server has no run-control "
                "channel, so a stop would not reach the other processes. Set "
                "BASELITH_RUN_EVENTS_BRIDGE=redis on the API and on the workers.",
            },
        )
    logger.error("run_stop_store_failed", extra={"error": str(exc)})
    return HTTPException(
        status_code=503,
        detail={
            "code": "stop_store_unavailable",
            "message": "Redis could not be read or written. Read the stops again "
            "before relying on one.",
        },
    )


async def _visible(user: AuthUser) -> list[Any]:
    """The stops in force that are ``user``'s to see."""
    from baselith.core.orchestration.run_stops import (
        StopChannelOffError,
        StopStoreError,
        list_stops,
    )

    try:
        stops = await list_stops()
    except (StopChannelOffError, StopStoreError) as exc:
        raise _problem(exc) from exc
    if is_platform_user(user):
        return stops
    return [stop for stop in stops if stop.tenant_id == user.tenant_id]


@router.post(
    "", response_model=RunStopSet, responses=problem_responses(401, 403, 409, 422, 503)
)
async def stop_runs(body: RunStopRequest, request: Request) -> dict[str, Any]:
    """Stop the runs in scope, and every one that starts until the stop is lifted.

    Runs that are executing are cancelled as ``POST /runs/{run_id}/cancel`` does:
    they end ``failed`` with ``error: cancelled`` and are not resumed. A run that
    starts under the stop ends the same way at once. Runs waiting for an approval
    stay as they are, and stop if they are resumed. Setting the same scope again
    replaces the stop, unless the platform set it and you are the tenant's
    administrator: then yours is added to it.

    * **200**: every process connected to the run-control channel confirmed the
      stop, and no run in scope is left in a process that did not.
    * **409 ``stop_not_confirmed``**: the stop **is in force**, but not everybody
      confirmed it. The message counts the processes and names the runs that may go
      on. Send the request again to check again.
    * **409 ``stop_channel_off``**: nothing was changed; the Redis run-events bridge
      is off on this server.
    * **503**: Redis could not be read or written.

    A process with the bridge off is noticed only while it executes a run.
    """
    from baselith.core.orchestration.checkpoint_factory import (
        get_default_checkpoint_store,
    )
    from baselith.core.orchestration.run_stops import (
        StopChannelOffError,
        StopStoreError,
        set_stop,
    )

    user = _admin(request)
    tenant_id, agent = _scope(body, user)
    try:
        report = await set_stop(
            get_default_checkpoint_store(),
            tenant_id=tenant_id,
            agent=agent,
            reason=body.reason,
            principal=user.user_id,
            by_platform=is_platform_user(user),
        )
    except (StopChannelOffError, StopStoreError) as exc:
        raise _problem(exc) from exc
    if not report.confirmed:
        raise HTTPException(
            status_code=409,
            detail={"code": "stop_not_confirmed", "message": _unconfirmed(report)},
        )
    return {
        **_state(report.stop, user),
        "confirmed_processes": report.confirmed_processes,
    }


def _unconfirmed(report: Any) -> str:
    """What is known, and what is not, about a stop nobody vouches for."""
    runs = report.unconfirmed_runs
    text = (
        f"The stop is in force, but {report.confirmed_processes} of "
        f"{report.processes} processes confirmed it."
    )
    if runs:
        named = ", ".join(runs[:_MAX_NAMED_RUNS])
        more = f" and {len(runs) - _MAX_NAMED_RUNS} more" * (
            len(runs) > _MAX_NAMED_RUNS
        )
        text += f" {len(runs)} runs may go on in a process that did not: {named}{more}."
    if not report.runs_checked:
        text += " The running runs could not all be checked."
    return text


@router.get(
    "", response_model=RunStopList, responses=problem_responses(401, 403, 409, 503)
)
async def stops_in_force(request: Request) -> dict[str, Any]:
    """The stops in force, oldest first.

    An administrator of the platform tenant sees all of them; any other sees those
    of their own tenant, not the wider ones that may cover it. Those the platform set
    come without reason and author.
    """
    user = _admin(request)
    return {"stops": [_state(stop, user) for stop in await _visible(user)]}


@router.delete(
    "/{stop_id}",
    response_model=RunStopState,
    responses=problem_responses(401, 403, 404, 409, 503),
)
async def lift(stop_id: str, request: Request) -> dict[str, Any]:
    """Lift a stop; runs start again. Those it ended stay ended.

    Other processes hear of it at once, or within seconds if they miss it. **404**
    for a stop that is not in force or not about your tenant, **403** for one the
    platform set.
    """
    from baselith.core.orchestration.run_stops import (
        StopChannelOffError,
        StopStoreError,
        lift_stop,
    )

    user = _admin(request)
    stop = next((s for s in await _visible(user) if s.stop_id == stop_id), None)
    if stop is None:
        raise HTTPException(status_code=404, detail="No such stop in force.")
    if stop.by_platform:
        require_platform_user(user, "lifting a stop the platform set")
    try:
        await lift_stop(stop, principal=user.user_id)
    except (StopChannelOffError, StopStoreError) as exc:
        raise _problem(exc) from exc
    return _state(stop, user)
