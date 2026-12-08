"""
Compliance endpoints for GDPR Art. 22 automated decisions.

Split from :mod:`baselith.plugins.api_routers.compliance` to keep both modules
small; the routes mount under the same ``/compliance`` prefix and share the
``compliance:manage`` scope.

They serve ``baselith.core.privacy.automated_decisions``, which stays in core,
and are its only HTTP exposure: each reports *which statutory safeguard is
missing*, so "is this decision process lawful?" gets a truthful answer instead
of a yes/no that hides an absent channel.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from baselith.core.api.pagination import PageParams, page_params, paginated

router = APIRouter(tags=["compliance"])


def _enforce(request: Request) -> None:
    from baselith.plugins.api_routers.compliance import _enforce as enforce_scope

    enforce_scope(request)


# === GDPR Art. 22 automated decisions =======================================


@router.get("/automated-decisions")
async def list_automated_decisions(
    request: Request,
    non_compliant_only: bool = False,
    page: PageParams = Depends(page_params),
) -> dict[str, Any]:
    """List Art. 22 decision-making activities and their safeguard posture."""
    _enforce(request)
    from baselith.core.privacy.automated_decisions import (
        get_automated_decision_registry,
    )

    registry = get_automated_decision_registry()
    activities = registry.non_compliant() if non_compliant_only else registry.all()
    return {
        **paginated(
            activities, page, key="activities", serialize=lambda a: a.to_dict()
        ),
        "in_scope": len(registry.in_scope()),
    }


@router.get("/automated-decisions/{activity_id}/subject-information")
async def subject_information(request: Request, activity_id: str) -> dict[str, Any]:
    """The Art. 15(1)(h) disclosure to hand a data subject on request."""
    _enforce(request)
    from baselith.core.privacy.automated_decisions import (
        get_automated_decision_registry,
    )

    activity = get_automated_decision_registry().get(activity_id)
    if activity is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Automated decision activity not found: {activity_id}",
        )
    return activity.subject_information()
