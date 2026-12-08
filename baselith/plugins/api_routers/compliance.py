"""
AI Governance / Compliance Router.

Admin endpoints over the AI system registry — the inventory, the Art. 6 risk
category, the lifecycle — plus the deployment-posture check, the audit-chain
verification and the GDPR Art. 22 automated-decision register, gated by the
``compliance:manage`` capability scope on top of ``require_user``. Mounted only
when ``COMPLIANCE_ENABLED`` is set.

These records exist to be *shown* — to a DPO, an internal auditor, a market
surveillance authority. Reaching them only from a Python REPL is not a surface
those readers have, which is why this router exists.

The API is deliberately read-heavy plus the few state transitions that carry a
regulatory meaning (register, reclassify, advance lifecycle).
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, StringConstraints

from baselith.core.api.pagination import PageParams, page_params, paginated
from baselith.core.auth.manager import AuthManager
from baselith.core.auth.types import AuthUser
from baselith.core.middleware import require_user
from baselith.core.observability.logging import get_logger
from baselith.plugins.api_routers.routes._platform import require_platform_credential

logger = get_logger(__name__)

router = APIRouter(
    prefix="/compliance", tags=["compliance"], dependencies=[Depends(require_user)]
)

_SCOPE = "compliance:manage"


def _enforce(request: Request) -> AuthUser:
    user: AuthUser | None = getattr(request.state, "user", None)
    AuthManager.enforce_scopes(user, _SCOPE)
    assert user is not None
    # No register here has a tenant column: one set of records per deployment.
    require_platform_credential(user, "the compliance registers")
    return user


#: Payload bounds. Registry records are persisted and rendered into audit
#: documents; nothing a reviewer reads needs more than these.
_Token = Annotated[str, StringConstraints(min_length=1, max_length=200)]
_MAX_LIST_ITEMS = 100


def _bounded_list() -> Any:
    return Field(default_factory=list, max_length=_MAX_LIST_ITEMS)


class RegisterSystemRequest(BaseModel):
    """Declare an AI system for the registry."""

    name: str = Field(..., min_length=1, max_length=200)
    version: str = Field(default="0.0.0", max_length=100)
    role: str = Field(default="provider", max_length=100)
    intended_purpose: str = Field(default="", max_length=10_000)
    description: str = Field(default="", max_length=10_000)
    annex_iii_areas: list[_Token] = _bounded_list()
    annex_i_product: bool = False
    art6_derogations: list[_Token] = _bounded_list()
    performs_profiling: bool = False
    interacts_with_humans: bool = False
    generates_synthetic_content: bool = False
    is_gpai_model: bool = False
    gpai_systemic_risk: bool = False
    provider_name: str | None = Field(default=None, max_length=200)
    deployers: list[_Token] = _bounded_list()
    member_states: list[_Token] = _bounded_list()
    models: list[_Token] = _bounded_list()
    human_oversight_contacts: list[_Token] = _bounded_list()
    prohibited_practices: list[_Token] = _bounded_list()


class LifecycleRequest(BaseModel):
    """Move a registered system to a new lifecycle stage."""

    stage: str = Field(..., min_length=1, max_length=100)


def _bad_request(exc: Exception) -> HTTPException:
    """Map a domain-level value error to a 400 with its message intact."""
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


# === Registry ===============================================================


@router.get("/systems")
async def list_systems(
    request: Request,
    risk_category: str | None = None,
    page: PageParams = Depends(page_params),
) -> dict[str, Any]:
    """List registered AI systems, optionally filtered by risk category."""
    _enforce(request)
    from baselith.core.compliance.registry import get_ai_system_registry
    from baselith.core.compliance.types import RiskCategory

    category = None
    if risk_category:
        try:
            category = RiskCategory(risk_category)
        except ValueError as exc:
            raise _bad_request(exc) from exc
    systems = await get_ai_system_registry().list_systems(risk_category=category)
    return paginated(systems, page, key="systems", serialize=lambda s: s.to_dict())


@router.post("/systems", status_code=status.HTTP_201_CREATED)
async def register_system(
    request: Request, payload: RegisterSystemRequest
) -> dict[str, Any]:
    """Register a system: screens Art. 5, derives the Art. 6 risk category.

    A declared prohibited practice yields a ``PROHIBITED`` record rather than a
    rejection — inventorying a banned system is a prerequisite to retiring it.
    Set ``COMPLIANCE_BLOCK_PROHIBITED_PRACTICES`` to refuse instead.
    """
    _enforce(request)
    from baselith.core.compliance.prohibited import ProhibitedPractice
    from baselith.core.compliance.registry import get_ai_system_registry
    from baselith.core.compliance.types import (
        AiSystem,
        AnnexIIIArea,
        Art6Derogation,
        OperatorRole,
    )
    from baselith.core.config.compliance import get_compliance_config

    try:
        practices = [ProhibitedPractice(p) for p in payload.prohibited_practices]
        system = AiSystem(
            name=payload.name,
            version=payload.version,
            role=OperatorRole(payload.role),
            intended_purpose=payload.intended_purpose,
            description=payload.description,
            annex_iii_areas=[AnnexIIIArea(a) for a in payload.annex_iii_areas],
            annex_i_product=payload.annex_i_product,
            art6_derogations=[Art6Derogation(d) for d in payload.art6_derogations],
            performs_profiling=payload.performs_profiling,
            interacts_with_humans=payload.interacts_with_humans,
            generates_synthetic_content=payload.generates_synthetic_content,
            is_gpai_model=payload.is_gpai_model,
            gpai_systemic_risk=payload.gpai_systemic_risk,
            provider_name=payload.provider_name,
            deployers=payload.deployers,
            member_states=payload.member_states,
            models=payload.models,
            human_oversight_contacts=payload.human_oversight_contacts,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc

    if practices and get_compliance_config().block_prohibited_practices:
        from baselith.core.compliance.prohibited import (
            ProhibitedPracticeError,
            enforce_practices,
        )

        try:
            enforce_practices(payload.name, practices)
        except ProhibitedPracticeError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc

    stored, classification = await get_ai_system_registry().register(
        system, prohibited_practices=practices or None
    )
    return {
        "system": stored.to_dict(),
        "classification": classification.to_dict() if classification else None,
    }


@router.get("/systems/{system_id}")
async def get_system(request: Request, system_id: str) -> dict[str, Any]:
    """Fetch one registered system with the obligations its category carries."""
    _enforce(request)
    from baselith.core.compliance.registry import (
        AiSystemNotFoundError,
        get_ai_system_registry,
    )

    registry = get_ai_system_registry()
    try:
        system = await registry.require(system_id)
    except AiSystemNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    return {
        "system": system.to_dict(),
        "obligations": await registry.obligations(system_id),
    }


@router.post("/systems/{system_id}/reclassify")
async def reclassify_system(request: Request, system_id: str) -> dict[str, Any]:
    """Re-derive the Art. 6 category after the system's facts changed."""
    _enforce(request)
    from baselith.core.compliance.registry import (
        AiSystemNotFoundError,
        get_ai_system_registry,
    )

    try:
        system, result = await get_ai_system_registry().reclassify(system_id)
    except AiSystemNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    return {"system": system.to_dict(), "classification": result.to_dict()}


@router.post("/systems/{system_id}/lifecycle")
async def advance_lifecycle(
    request: Request, system_id: str, payload: LifecycleRequest
) -> dict[str, Any]:
    """Move a system to a new lifecycle stage, stamping the relevant date."""
    _enforce(request)
    from baselith.core.compliance.registry import (
        AiSystemNotFoundError,
        get_ai_system_registry,
    )
    from baselith.core.compliance.types import LifecycleStage

    try:
        stage = LifecycleStage(payload.stage)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    try:
        system = await get_ai_system_registry().advance_lifecycle(system_id, stage)
    except AiSystemNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    return system.to_dict()


@router.get("/summary")
async def inventory_summary(request: Request) -> dict[str, Any]:
    """Inventory roll-up: counts by category, and the open Art. 49 duties."""
    _enforce(request)
    from baselith.core.compliance.registry import get_ai_system_registry

    return await get_ai_system_registry().summary()


@router.get("/pending-registration")
async def pending_registration(
    request: Request, page: PageParams = Depends(page_params)
) -> dict[str, Any]:
    """Systems owing an Art. 49 EU-database registration that has not happened."""
    _enforce(request)
    from baselith.core.compliance.registry import get_ai_system_registry

    pending = await get_ai_system_registry().unregistered_with_authority()
    return paginated(pending, page, key="systems", serialize=lambda s: s.to_dict())


# The GDPR Art. 22 routes live in a sibling module and mount under this same
# prefix and scope.
from baselith.plugins.api_routers.routes.compliance_automated_decisions import (  # noqa: E402
    router as _automated_decisions_router,
)

router.include_router(_automated_decisions_router)


# === Deployment posture =====================================================


@router.get("/profile")
async def compliance_profile(request: Request) -> dict[str, Any]:
    """Check the running configuration against the declared profile.

    Read-only: reports gaps with the article behind each, and never switches a
    subsystem on.
    """
    _enforce(request)
    from baselith.core.compliance.profile import evaluate_profile

    return evaluate_profile().to_dict()


@router.get("/audit/verify")
async def verify_audit_chain(request: Request) -> dict[str, Any]:
    """Verify the audit trail's hash chain (AI Act Art. 12 evidence integrity)."""
    _enforce(request)
    from baselith.core.observability.audit_setup import get_durable_audit_sink

    sink = get_durable_audit_sink()
    if sink is None:
        return {
            "ok": None,
            "reason": "no durable audit sink configured (set AUDIT_DB_PATH)",
        }
    # The whole trail is re-hashed: a worker thread, never the event loop.
    return (await asyncio.to_thread(sink.verify_chain)).to_dict()
