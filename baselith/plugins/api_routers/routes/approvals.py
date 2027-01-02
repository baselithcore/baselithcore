"""
Human-in-the-loop approvals API.

Operator surface for the durable approval flow
(:mod:`baselith.core.orchestration.checkpoint` + ``AutonomyPolicy``): list runs paused
``awaiting_approval``, record an approve/deny decision, and resume the run so
the approval gate consumes the decision.

Mounted only when ``ORCHESTRATOR_CHECKPOINT_ENABLED`` is set (see
``ApiRoutersPlugin.get_routers``); protected by the same admin Basic Auth as
the admin router — approvals are operator actions.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from baselith.core.api.pagination import (
    PageParams,
    PaginationError,
    decode_cursor,
    encode_cursor,
    normalize_limit,
    page_params,
)
from baselith.core.models.chat import MAX_ID_LENGTH
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    ApprovalPrincipal,
    CheckpointLeaseHeldError,
    record_approval_decision,
)
from baselith.core.orchestration.checkpoint_approvals import (
    DECISION_ALREADY_DECIDED,
    DECISION_MISMATCH,
)
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.checkpoint_factory import get_default_checkpoint_store
from baselith.core.orchestration.checkpoint_projection import (
    load_checkpoints,
    started_by_orchestrator,
)
from baselith.plugins.api_routers.routes.admin import verify_credentials
from baselith.plugins.api_routers.schemas import (
    ApprovalRecorded,
    PendingApprovalPage,
    RunResumed,
    problem_responses,
)

logger = get_logger(__name__)

router = APIRouter(
    prefix="/approvals",
    tags=["approvals"],
    dependencies=[Depends(verify_credentials)],
)


#: How this router's reviewers authenticate. The whole router sits behind the
#: admin Basic Auth dependency, so every decision recorded here was made by
#: whoever holds the admin credentials — and the audit trail says so.
_AUTH_METHOD = "http_basic_admin"


class ApprovalDecision(BaseModel):
    """Reviewer decision payload for a paused run.

    ``approver`` is **not** the identity. Who decided comes from the
    authenticated request; a body field is a string the client chose, which
    answers none of the questions an auditor asks. It is kept only as an
    optional display label recorded beside the real principal.

    ``tool_name`` and ``args_digest`` bind the decision to the request the
    reviewer read: echo the values ``GET /approvals`` returned under
    ``pending_approval``. When either is sent, the decision is recorded only if
    the run's pending request still matches it. Omitting both is deprecated:
    the decision then lands on whatever the run holds pending when it arrives.
    """

    approved: bool
    approver: str | None = Field(
        default=None,
        max_length=200,
        description="Optional display label. The recorded identity always "
        "comes from the authenticated request, never from this field.",
    )
    reason: str | None = Field(default=None, max_length=2000)
    tool_name: str | None = Field(
        default=None,
        max_length=200,
        description="The tool the reviewer read (``pending_approval.tool_name`` "
        "of the listing). The decision is refused with 409 if the run now "
        "waits on another tool.",
    )
    args_digest: str | None = Field(
        default=None,
        max_length=128,
        description="The arguments the reviewer read "
        "(``pending_approval.args_digest`` of the listing). The decision is "
        "refused with 409 if the run now waits on a call with other "
        "arguments, or on one that carries no digest. Omitting both "
        "``tool_name`` and ``args_digest`` is deprecated.",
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


#: The listing window: ``list_runs`` returns at most this many pending runs,
#: newest first. Pages are cut from that window with a keyset cursor.
_LISTING_WINDOW = 500


def _pending_entry(run_id: str, checkpoint: Any) -> dict[str, Any] | None:
    if checkpoint is None or checkpoint.status != STATUS_AWAITING_APPROVAL:
        return None
    request = dict(checkpoint.pending_approval or {})
    request.pop("decision", None)
    return {
        "run_id": run_id,
        "tenant_id": checkpoint.tenant_id,
        "query": checkpoint.query,
        "intent": checkpoint.intent,
        "pending_approval": request,
        "updated_at": checkpoint.updated_at,
    }


def _keyset(page: PageParams) -> tuple[float, str] | None:
    """The ``(updated_at, run_id)`` the previous page ended on, if any."""
    if not page.cursor:
        return None
    try:
        data = decode_cursor(page.cursor)
        return float(data["u"]), str(data["r"])
    except (PaginationError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=400, detail="Invalid pagination cursor"
        ) from exc


@router.get(
    "",
    response_model=PendingApprovalPage,
    responses=problem_responses(400, 401, 422, 503),
)
async def list_pending_approvals(
    tenant_id: str | None = Query(default=None, max_length=MAX_ID_LENGTH),
    page: PageParams = Depends(page_params),
) -> dict[str, Any]:
    """List runs durably paused awaiting a reviewer decision (cursor-paginated).

    Newest first. The cursor is a keyset on ``(updated_at, run_id)``, so a
    decision landing between two page fetches (which removes that run from
    the listing) never makes the next page skip or repeat an entry. The
    listing covers the :data:`_LISTING_WINDOW` most recent pending runs.
    """
    store = _require_store()
    limit = normalize_limit(page.limit)
    after = _keyset(page)
    rows = await store.list_runs(
        tenant_id=tenant_id, status=STATUS_AWAITING_APPROVAL, limit=_LISTING_WINDOW
    )
    if len(rows) >= _LISTING_WINDOW:
        logger.warning(
            "approvals_listing_window_full",
            extra={"window": _LISTING_WINDOW, "tenant_id": tenant_id},
        )
    keyed = sorted(
        ((float(r.get("updated_at") or 0.0), str(r.get("run_id") or "")) for r in rows),
        reverse=True,
    )
    if after is not None:
        keyed = [k for k in keyed if k < after]
    page_keys = keyed[:limit]
    has_more = len(keyed) > limit
    # Only the page is loaded (the summaries carry no payload), in one
    # statement where the store can: a page of 200 loaded one run per
    # connection queued on the pool until it refused the rest.
    loaded = await load_checkpoints(store, [run_id for _, run_id in page_keys])
    pending = [
        entry
        for _, run_id in page_keys
        if (entry := _pending_entry(run_id, loaded.get(run_id))) is not None
    ]
    next_cursor = (
        encode_cursor({"u": page_keys[-1][0], "r": page_keys[-1][1]})
        if has_more and page_keys
        else None
    )
    return jsonable_encoder(
        {
            "pending": pending,
            "count": len(pending),
            "next_cursor": next_cursor,
            "has_more": has_more,
        }
    )


def _conflict(code: str, message: str) -> HTTPException:
    """A 409 whose problem document carries a stable, distinguishable ``code``."""
    return HTTPException(status_code=409, detail={"code": code, "message": message})


@router.post(
    "/{run_id}/decision",
    response_model=ApprovalRecorded,
    responses=problem_responses(401, 404, 409, 422, 503),
)
async def decide(
    run_id: str,
    decision: ApprovalDecision,
    reviewer: str = Depends(verify_credentials),
) -> dict[str, Any]:
    """Record an approve/deny decision on a paused run.

    The decision is consumed by the approval gate on the next resume: the run
    continues (approved) or aborts with a denial (denied).

    The reviewer is the **authenticated** admin the Basic Auth dependency
    established, not anything the request body claims: an approval is a human
    taking responsibility for a side effect the policy refused to let the
    agent take alone, and an identity the caller typed is not evidence of who
    that human was. (Every reviewer of this router shares that one admin
    credential, so the record says *an administrator* decided, not which
    person; per-person attribution needs per-person authentication in front of
    the router.)

    A request holds **one** decision: a second one on the same request answers
    **409** (``approval_already_decided``) instead of replacing the first, so a
    denial cannot be overwritten before the resume. With ``tool_name`` and/or
    ``args_digest`` the decision is also bound to the request the reviewer read:
    one that no longer matches (the run moved on to another call, a stale tab, a
    retried POST) answers **409** (``approval_mismatch``) and records nothing.
    ``bound`` in the response says whether such a check was asked for; omitting
    both fields still works, is deprecated, and is logged.
    """
    store = _require_store()
    principal = ApprovalPrincipal(id=reviewer, auth_method=_AUTH_METHOD)
    bound = decision.tool_name is not None or decision.args_digest is not None
    if not bound:
        logger.warning(
            "approval_decision_unbound run=%s: the decision names neither "
            "tool_name nor args_digest, so it applies to whatever the run holds "
            "pending (deprecated; echo the listing's values)",
            run_id,
        )
    why: list[str] = []
    try:
        recorded = await record_approval_decision(
            store,
            run_id,
            decision.approved,
            approver=principal,
            reason=decision.reason,
            approver_label=decision.approver,
            expected_tool=decision.tool_name,
            expected_digest=decision.args_digest,
            allow_overwrite=False,
            reason_out=why,
        )
    except CheckpointConflictError as exc:
        raise _conflict(
            "approval_conflict",
            f"Run '{run_id}' changed while the decision was recorded; "
            "read the pending request again.",
        ) from exc
    if not recorded:
        if why[:1] == [DECISION_ALREADY_DECIDED]:
            raise _conflict(
                "approval_already_decided",
                f"The pending request of run '{run_id}' already holds a "
                "decision; it cannot be replaced.",
            )
        if why[:1] == [DECISION_MISMATCH]:
            raise _conflict(
                "approval_mismatch",
                f"The pending request of run '{run_id}' is not the one this "
                "decision names (tool_name / args_digest); read it again.",
            )
        raise HTTPException(
            status_code=404,
            detail=f"Run '{run_id}' not found or has no pending approval.",
        )
    logger.info(
        "approval_decision_recorded run=%s approved=%s approver=%s auth=%s bound=%s",
        run_id,
        decision.approved,
        principal.id,
        principal.auth_method,
        bound,
    )
    return {
        "run_id": run_id,
        "recorded": True,
        "approved": decision.approved,
        "bound": bound,
    }


@router.post(
    "/{run_id}/resume",
    response_model=RunResumed,
    responses=problem_responses(401, 404, 409, 500, 503),
)
async def resume(run_id: str) -> dict[str, Any]:
    """Resume a checkpointed run: after a recorded decision, or to start a fork.

    Completed tool steps replay from the checkpoint; the approval gate
    consumes the recorded decision and the run continues or aborts.

    The run is re-entered under the tenant that **owns the checkpoint**, not
    the operator's ambient tenant: this route is admin-authenticated, so the
    request carries whatever tenant the admin credentials resolve to, and a
    resumed run inheriting it would read and write another tenant's memory
    and storage. Same binding the crash-recovery sweep applies.

    The request inputs the run started with (strategy, tool names, history,
    attachment references…) are restored from the checkpoint by the
    orchestrator, exactly as on a crash-recovery resume. A run another
    executor is still running (live lease) answers **409** and is untouched, and
    so is one the orchestrator did not start (``run_not_orchestrated``): the
    feature that keeps it in this store reads the decision and goes on by itself.
    """
    store = _require_store()
    checkpoint = await store.load(run_id)
    if checkpoint is None:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")
    if not started_by_orchestrator(checkpoint):
        raise _conflict(
            "run_not_orchestrated",
            f"Run '{run_id}' was not started by the orchestrator; whatever "
            "started it goes on once a decision is recorded.",
        )

    from baselith.core.chat import chat_service
    from baselith.core.context import reset_tenant_context, set_tenant_context

    owner = checkpoint.tenant_id
    context: dict[str, Any] = {"tenant_id": owner} if owner else {}
    token = set_tenant_context(owner) if owner else None
    try:
        result = await chat_service.agent.process(
            checkpoint.query or "",
            context=context,
            run_id=run_id,
            resume=True,
        )
    except HTTPException:
        raise
    except CheckpointLeaseHeldError as exc:
        raise HTTPException(
            status_code=409, detail=f"Run '{run_id}' is being executed elsewhere."
        ) from exc
    except Exception as exc:
        logger.error("approval_resume_failed run=%s error=%s", run_id, exc)
        # The exception text can carry provider/storage internals; it stays in
        # the operator log, keyed by run id.
        raise HTTPException(status_code=500, detail="Resume failed.") from exc
    finally:
        if token is not None:
            reset_tenant_context(token)
    # A queued run that paused is still ``awaiting_approval`` on its task and
    # owes its originator a terminal event: report the resumed outcome the way
    # the crash-recovery sweep does (completed, failed, or paused again).
    from baselith.core.orchestration.run_completion import notify_resumed_completion

    await notify_resumed_completion(checkpoint, result)
    # The agent loop's result is arbitrary: keep the pre-model wire encoding.
    return jsonable_encoder({"run_id": run_id, "result": result})
