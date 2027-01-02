"""``GET /runs`` and ``GET /runs/{run_id}``: what happened in a run.

The answer comes from the run's checkpoint
(:mod:`baselith.core.orchestration.run_report`), whatever store holds it, and names
no content: not the question, the answer, arguments, results or retrieved text.

One tenant at a time. ``tenant_id`` picks it, otherwise the request's own; a run of
another tenant answers the 404 an unknown id does.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any, Literal

from fastapi import HTTPException, Query
from pydantic import BaseModel, Field

from baselith.core.api.pagination import (
    PageParams,
    PaginationError,
    decode_cursor,
    encode_cursor,
    normalize_limit,
)
from baselith.core.models.chat import MAX_ID_LENGTH

RunStatus = Literal[
    "not_started", "running", "awaiting_approval", "completed", "failed"
]
TenantQuery = Annotated[
    str | None,
    Query(
        max_length=MAX_ID_LENGTH,
        description="The tenant whose runs to read; the request's own by default.",
    ),
]


class RunOrigin(BaseModel):
    """The state a fork was made from."""

    run_id: str
    version: int


class RunLine(BaseModel):
    """One run of ``GET /runs``."""

    run_id: str
    tenant_id: str
    intent: str | None
    status: str
    error_code: str | None = Field(description="Why it failed; null otherwise.")
    steps: int = Field(description="Steps recorded so far")
    duration_ms: float = Field(
        description="From the start to the last write, approval pauses included."
    )
    cost_usd: float | None
    tokens: int | None
    forked_from: RunOrigin | None
    started_at: float
    updated_at: float


class RunPage(BaseModel):
    """``GET /runs`` — newest first, keyset-paginated."""

    runs: list[RunLine]
    count: int = Field(description="Runs on this page")
    next_cursor: str | None = Field(description="Pass as `cursor` for the next page.")
    has_more: bool


class RunStep(BaseModel):
    """One model turn, tool call or refusal."""

    tool: str = Field(description="Tool name, or the step's kind (`llm_turn`, …).")
    scope: str | None = Field(
        description="The unit it ran in: a crew member, a workflow node…"
    )
    category: str | None
    outcome: str | None = Field(
        description="`success`, `failure`, `refused` or `unknown` (it may have taken "
        "effect); null on a step recorded by an earlier release."
    )
    error_code: str | None = Field(description="Why, unless it succeeded.")
    duration_ms: float | None
    at: float | None = Field(description="When it ended")
    recorded: bool = Field(
        description="A resume replays it. False for a refused or failed call, which "
        "would be made again."
    )


class RunPending(BaseModel):
    """What a paused run waits for."""

    tool: str | None
    category: str | None


class RunUsage(BaseModel):
    """What the run has spent; null where nothing counted it."""

    iterations: int | None
    tool_calls: int | None
    tokens: int | None
    cost_usd: float | None
    context_tokens: int | None = Field(description="Size of the last prompt")


class RunReference(BaseModel):
    """Something the run was given to read: never its text."""

    id: str
    score: float | None


class RunReport(BaseModel):
    """``GET /runs/{run_id}`` — what happened in a run, without its content."""

    run_id: str
    tenant_id: str
    intent: str | None
    status: str
    error_code: str | None = Field(
        description="Why it failed: `budget_exceeded`, `provider_unavailable`, "
        "`input_blocked`, `invalid_request`, `cancelled`, `checkpoint_conflict`, "
        "`interrupted_by_shutdown`, `stale`, `resume_unfinished`, "
        "`resume_attempts_exhausted` or `run_failed`."
    )
    error_detail: str | None = Field(
        description="The server's own wording, or the type of the error. Null when "
        "the recorded text could quote the request or the answer."
    )
    waiting_for: RunPending | None
    forked_from: RunOrigin | None
    started_at: float
    updated_at: float
    ended_at: float | None
    duration_ms: float = Field(
        description="From the start to the last write, approval pauses included."
    )
    usage: RunUsage
    steps: list[RunStep] = Field(description="In the order they ended")
    calls_dropped: int = Field(
        description="Refused and failed calls beyond the 200 kept per run"
    )
    references: dict[str, list[RunReference]] = Field(
        description="`documents`, `memories` and `user_memories` the run was given"
    )
    resume_attempts: int
    version: int


@contextmanager
def _tenant_bound(tenant_id: str | None) -> Iterator[str]:
    """Read as ``tenant_id`` (default: the request's tenant), and name it.

    Bound, not only filtered on: under row-level security the database answers
    for the bound tenant alone.
    """
    from baselith.core.context import (
        get_tenant_or_default,
        is_reserved_tenant,
        reset_tenant_context,
        set_tenant_context,
    )

    tenant = tenant_id or get_tenant_or_default()
    if is_reserved_tenant(tenant):
        raise HTTPException(status_code=400, detail="This tenant id is reserved.")
    token = set_tenant_context(tenant)
    try:
        yield tenant
    finally:
        reset_tenant_context(token)


def _before(page: PageParams) -> tuple[float, str] | None:
    if not page.cursor:
        return None
    try:
        data = decode_cursor(page.cursor)
        return float(data["u"]), str(data["r"])
    except (PaginationError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=400, detail="Invalid pagination cursor"
        ) from exc


def _listed_at(row: dict[str, Any]) -> float:
    return float(row.get("listed_at") or row["updated_at"])


async def run_page(
    store: Any, page: PageParams, *, tenant_id: str | None, status: str | None
) -> dict[str, Any]:
    """One page of a tenant's runs, newest first."""
    from baselith.core.orchestration.checkpoint_history import list_runs

    limit = normalize_limit(page.limit)
    before = _before(page)
    with _tenant_bound(tenant_id) as tenant:
        rows = await list_runs(
            store, tenant_id=tenant, status=status, limit=limit + 1, before=before
        )
    shown = rows[:limit]
    more = len(rows) > limit
    last = shown[-1] if shown else None
    return {
        "runs": [
            {
                **row,
                "tenant_id": row.get("tenant_id") or "default",
                "steps": row["trajectory_length"],
                "started_at": row["created_at"],
            }
            for row in shown
        ],
        "count": len(shown),
        "next_cursor": (
            encode_cursor({"u": _listed_at(last), "r": last["run_id"]})
            if more and last
            else None
        ),
        "has_more": more,
    }


async def run_report(
    store: Any, run_id: str, *, tenant_id: str | None
) -> dict[str, Any]:
    """The report of one run of the tenant, or 404."""
    from baselith.core.orchestration.run_report import explain_run
    from baselith.plugins.api_routers.routes._run_http import not_found

    with _tenant_bound(tenant_id) as tenant:
        checkpoint = await store.load(run_id)
    if checkpoint is None or (checkpoint.tenant_id or "default") != tenant:
        raise not_found(run_id)
    return explain_run(checkpoint)


async def audit_fork(
    principal: str, run_id: str, source_run_id: str, version: int, tenant: str | None
) -> None:
    """Record who made a fork, and of what."""
    from baselith.core.observability.audit import AuditEventType, get_audit_logger

    await get_audit_logger().log(
        AuditEventType.RUN_FORK,
        user_id=principal,
        resource=run_id,
        action="fork",
        tenant_id=tenant,
        details={
            "run_id": run_id,
            "source_run_id": source_run_id,
            "source_version": version,
            "auth_method": "http_basic_admin",
        },
    )
