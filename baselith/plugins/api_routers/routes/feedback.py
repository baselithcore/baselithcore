"""
Feedback Router.

Handles user feedback ingestion and aggregation for agent responses.
Used to measure generation quality and trigger self-improvement loops.
"""

import hashlib
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import ValidationError

from baselith.core.auth.scopes import SCOPE_FEEDBACK_WRITE
from baselith.core.context import get_current_tenant_id
from baselith.core.middleware.scope_gate import require_scope
from baselith.core.middleware.security import require_admin
from baselith.core.middleware.security import require_user as require_user
from baselith.core.models.chat import (
    MAX_FEEDBACK_SOURCES,
    FeedbackDocumentReference,
    FeedbackRequest,
    bound_source_item,
)
from baselith.core.observability import telemetry
from baselith.core.observability.logging import get_logger
from baselith.core.observability.metrics import FEEDBACK_RECEIVED_TOTAL
from baselith.core.services.feedback_service import get_feedback_service
from baselith.plugins.api_routers.schemas import FeedbackAck, problem_responses

logger = get_logger(__name__)

router = APIRouter(prefix="", tags=["feedback"])

#: ``GET /feedbacks`` page size when the caller passes no ``limit``.
DEFAULT_FEEDBACK_PAGE_SIZE = 50
#: Hard ceiling on one ``GET /feedbacks`` page.
MAX_FEEDBACK_PAGE_SIZE = 200


def _invalid_sources(message: str) -> HTTPException:
    """The ``422`` for a ``sources`` list that is too long or has an oversized field.

    Same envelope as the other validation failure of this route; the message
    names the limit, never the offending content.
    """
    return HTTPException(
        status_code=422,
        detail={
            "message": "Invalid feedback payload",
            "errors": [{"loc": ["body", "sources"], "msg": message}],
        },
    )


def _check_source_count(raw_sources: Any) -> None:
    """Refuse an oversized ``sources`` list before anything iterates it."""
    items = raw_sources if isinstance(raw_sources, list) else [raw_sources]
    if len(items) > MAX_FEEDBACK_SOURCES:
        raise _invalid_sources(
            f"sources accepts at most {MAX_FEEDBACK_SOURCES} entries"
        )


def _normalize_sources_payload(raw_sources: Any) -> list[dict[str, Any]] | None:
    """
    Format source references for storage and analytics.

    The list and every reference are bounded here as well as on
    :class:`~baselith.core.models.chat.FeedbackRequest`: this runs for the legacy
    fallback branch too, which a payload the model refused lands on, and a limit
    that only the model enforced would not hold for it.

    Args:
        raw_sources: Raw input sources payload.

    Returns:
        A list of normalized source dictionaries, or None if invalid.

    Raises:
        HTTPException: 422 when the list is over :data:`MAX_FEEDBACK_SOURCES` or
            a reference is over its per-field limits.
    """
    if not raw_sources:
        return None

    normalized: list[dict[str, Any]] = []

    _check_source_count(raw_sources)
    if isinstance(raw_sources, list):
        items = raw_sources
    else:
        items = [raw_sources]

    for source in items:
        if isinstance(source, FeedbackDocumentReference):
            normalized.append(source.model_dump(exclude_none=True))
            continue

        if isinstance(source, dict):
            try:
                bound_source_item(source)
            except ValueError as exc:
                raise _invalid_sources(str(exc)) from exc
            cleaned = {
                str(key): value for key, value in source.items() if value is not None
            }
            if cleaned:
                normalized.append(cleaned)

    return normalized or None


@router.post(
    "/feedback",
    response_model=FeedbackAck,
    # ``comment`` is in the body only when the caller sent one.
    response_model_exclude_unset=True,
    responses=problem_responses(401, 403, 422),
)
async def feedback(
    payload: dict[str, Any] = Body(...),
    _: str = Depends(require_scope(SCOPE_FEEDBACK_WRITE)),
) -> dict[str, object]:
    """
    Records a feedback (positive|negative) for a generated response.
    - Data is saved to the PostgreSQL database (configurable via the dedicated environment variables).
    - `sources` takes at most 50 references, each within its per-field limits
      (`document_id` 256 characters, `title` 512, `url`/`path` 2048); more is a 422.
    """
    # Before the model, so a list the route will refuse is never validated item
    # by item first.
    _check_source_count(payload.get("sources"))
    try:
        req = FeedbackRequest(**payload)
        sources_payload = _normalize_sources_payload(req.sources)
        conversation_id = req.conversation_id
        query = req.query
        answer = req.answer
        feedback_value: Any = req.feedback
        comment = req.comment.strip() if isinstance(req.comment, str) else None
    except ValidationError as exc:
        # fallback for legacy/non-conforming payload. Apply the same length
        # caps as FeedbackRequest so this branch cannot be used to persist
        # unbounded attacker-supplied text (up to the request-size limit).
        query = str(payload.get("query") or "").strip()[:8000]
        answer = str(payload.get("answer") or "").strip()[:32000]
        feedback_value = str(payload.get("feedback") or "").strip().lower()
        if feedback_value not in {"positive", "negative"}:
            raise HTTPException(
                status_code=422,
                # No ``input``/``ctx``/``url``: the input is the caller's own
                # (possibly body-size-limit large) payload, and ``ctx`` can hold
                # the exception object a custom validator raised.
                detail={
                    "message": "Invalid feedback payload",
                    "errors": exc.errors(
                        include_url=False, include_context=False, include_input=False
                    ),
                },
            ) from exc
        raw_conversation_id = payload.get("conversation_id")
        conversation_id = (
            str(raw_conversation_id)[:128] if raw_conversation_id is not None else None
        )
        sources_payload = _normalize_sources_payload(payload.get("sources"))
        raw_comment = payload.get("comment")
        comment = raw_comment.strip()[:4000] if isinstance(raw_comment, str) else None

    feedback_service = get_feedback_service()
    await feedback_service.insert_feedback(
        query,
        answer,
        feedback_value,
        conversation_id=conversation_id,
        sources=sources_payload,
        comment=comment,
    )
    telemetry.increment(f"feedback.{feedback_value}")
    FEEDBACK_RECEIVED_TOTAL.labels(sentiment=feedback_value).inc()
    query_hash = hashlib.sha256(query.encode("utf-8")).hexdigest()[:16] if query else ""
    logger.info(
        "feedback_recorded",
        extra={
            "event": "feedback_recorded",
            "tenant_id": get_current_tenant_id(),
            "feedback": feedback_value,
            "conversation_id": conversation_id,
            "query_hash": query_hash,
            "has_comment": bool(comment),
            "source_count": len(sources_payload) if sources_payload else 0,
        },
    )
    sanitized_payload = {
        "query": query,
        "answer": answer,
        "feedback": feedback_value,
        "conversation_id": conversation_id,
        "sources": sources_payload,
    }
    if comment:
        sanitized_payload["comment"] = comment
    return {"status": "ok", "received": sanitized_payload}


@router.get("/feedbacks")
async def list_feedbacks(
    _: str = Depends(require_admin),
    feedback: Literal["positive", "negative"] | None = Query(
        default=None,
        description="Filter results by feedback type: 'positive' or 'negative'",
    ),
    limit: int = Query(
        default=DEFAULT_FEEDBACK_PAGE_SIZE,
        ge=1,
        le=MAX_FEEDBACK_PAGE_SIZE,
        description="Number of records to return, newest first (default 50, max 200)",
    ),
) -> list[dict[str, object]]:
    """
    Returns the most recent feedback entries for the caller's tenant.
    - If `feedback` is specified, filters by type ('positive' or 'negative').
    - Always bounded: omitting `limit` returns the default page, never the
      whole table (an unset limit used to translate into no SQL ``LIMIT``).
    """
    feedback_service = get_feedback_service()
    return await feedback_service.get_feedbacks(feedback, limit=limit)
