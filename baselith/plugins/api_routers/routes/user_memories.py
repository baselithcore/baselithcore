"""What the assistant remembers about the signed-in user, and who may switch it on.

**The user's own memories** (:data:`router`, ``/memories``). A person sees every
fact stored about them, deletes one or all, and pauses the feature for
themselves. The owner is always the authenticated caller: no route takes a user
id, and an id that belongs to somebody else answers the same **404** as one that
does not exist. A caller that is not a person (an API key, an agent acting by
delegation) has no memories and gets **403**.

**The tenant's switch** (:data:`admin_router`,
``/admin/tenants/{tenant_id}/user-memory``), behind the admin console's
credentials. Off until an administrator turns it on.

Mounted only when ``USER_MEMORY_ENABLED`` is set (see
``ApiRoutersPlugin.get_routers``).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel, Field

from baselith.core.auth.scopes import SCOPE_MEMORY_READ, SCOPE_MEMORY_WRITE
from baselith.core.config.memory import get_user_memory_config
from baselith.core.context import (
    is_reserved_tenant,
    reset_tenant_context,
    set_tenant_context,
)
from baselith.core.middleware import require_scope
from baselith.core.models.chat import MAX_ID_LENGTH
from baselith.core.observability.audit import AuditEventType, get_audit_logger
from baselith.core.services.user_memory.owner import current_owner
from baselith.core.services.user_memory.service import (
    MemoryHeldError,
    get_user_memory_service,
)
from baselith.plugins.api_routers.routes.admin import verify_credentials
from baselith.plugins.api_routers.schemas import problem_responses

router = APIRouter(prefix="/memories", tags=["memories"])
admin_router = APIRouter(prefix="/admin/tenants", tags=["admin", "memories"])

_READ = [Depends(require_scope(SCOPE_MEMORY_READ))]
_WRITE = [Depends(require_scope(SCOPE_MEMORY_WRITE))]

TenantId = Annotated[
    str, Path(min_length=1, max_length=MAX_ID_LENGTH, pattern=r"^[^\x00-\x1f\x7f]+$")
]


_RESTRICTED = (
    "Whether an administrator restricted the use of your data after a request "
    "about it; resuming does not lift that"
)


class MemoryView(BaseModel):
    """One stored fact."""

    id: str
    topic: str = Field(
        description="identity, preference, work, project, skill or interest"
    )
    content: str
    created_at: datetime = Field(description="When you first said it")
    updated_at: datetime = Field(description="When you last said it")
    expires_at: datetime = Field(description="When it is deleted, unless you repeat it")
    conversation_id: str | None = Field(description="Where you last said it")


class MemoryList(BaseModel):
    """Everything remembered about the caller."""

    active: bool = Field(
        description="Whether new facts are learned and the stored ones are used"
    )
    paused: bool = Field(description="Whether you paused it")
    restricted: bool = Field(description=_RESTRICTED)
    retention_days: int
    memories: list[MemoryView]


class MemoriesDeleted(BaseModel):
    """Outcome of deleting every memory."""

    deleted: int


class MemorySettings(BaseModel):
    """The caller's own switch."""

    paused: bool


class MemorySettingsView(MemorySettings):
    """The caller's switch and what results from it."""

    restricted: bool = Field(description=_RESTRICTED)
    active: bool


class TenantMemorySwitch(BaseModel):
    """The tenant's switch."""

    enabled: bool


def person() -> str:
    """The caller, when it is a person acting in person; **403** otherwise."""
    owner = current_owner()
    if owner is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Memories belong to a signed-in person: an API key or an agent "
            "acting for somebody has none.",
        )
    return owner


Person = Annotated[str, Depends(person)]


def _held() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Your data is on hold while a request about it is open, so it "
        "cannot be deleted yet. You can pause memories meanwhile.",
    )


def _when(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=UTC)


@router.get(
    "",
    response_model=MemoryList,
    dependencies=_READ,
    responses=problem_responses(401, 403),
)
async def list_memories(user_id: Person) -> MemoryList:
    """Everything remembered about you, the latest first.

    Also answers while memories are paused, or switched off for your
    organisation: what is stored stays visible until it is deleted or expires.
    """
    service = get_user_memory_service()
    state = await service.status(user_id)
    return MemoryList(
        active=state.active,
        paused=state.paused,
        restricted=state.restricted,
        retention_days=get_user_memory_config().retention_days,
        memories=[
            MemoryView(
                id=memory.id,
                topic=memory.topic,
                content=memory.content,
                created_at=_when(memory.created_at),
                updated_at=_when(memory.updated_at),
                expires_at=_when(service.expires_at(memory)),
                conversation_id=memory.conversation_id,
            )
            for memory in await service.list_for(user_id)
        ],
    )


@router.put(
    "/settings",
    response_model=MemorySettingsView,
    dependencies=_WRITE,
    responses=problem_responses(401, 403, 422),
)
async def update_settings(user_id: Person, body: MemorySettings) -> MemorySettingsView:
    """Pause memories for yourself, or resume them.

    While paused nothing new is learned and nothing stored is used. Pausing
    deletes nothing: use ``DELETE /memories`` for that.
    """
    state = await get_user_memory_service().set_paused(user_id, body.paused)
    return MemorySettingsView(
        paused=state.paused, restricted=state.restricted, active=state.active
    )


@router.delete(
    "",
    response_model=MemoriesDeleted,
    dependencies=_WRITE,
    responses=problem_responses(401, 403, 409),
)
async def delete_memories(user_id: Person) -> MemoriesDeleted:
    """Delete everything remembered about you.

    **409** while your data is on hold because a request about it is open.
    """
    try:
        removed = await get_user_memory_service().clear(user_id)
    except MemoryHeldError as exc:
        raise _held() from exc
    await get_audit_logger().log(
        AuditEventType.PRIVACY_ERASE,
        resource=user_id,
        action="user_memories_cleared",
        details={"removed": removed},
    )
    return MemoriesDeleted(deleted=removed)


@router.delete(
    "/{memory_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=_WRITE,
    responses=problem_responses(401, 403, 404, 409),
)
async def delete_memory(
    user_id: Person, memory_id: Annotated[str, Path(max_length=MAX_ID_LENGTH)]
) -> None:
    """Delete one memory. **404** when you have none with that id."""
    try:
        found = await get_user_memory_service().delete(user_id, memory_id)
    except MemoryHeldError as exc:
        raise _held() from exc
    if not found:
        raise HTTPException(status_code=404, detail="Memory not found")


@admin_router.get(
    "/{tenant_id}/user-memory",
    response_model=TenantMemorySwitch,
    responses=problem_responses(400, 401),
)
async def tenant_switch(
    tenant_id: TenantId, _admin: str = Depends(verify_credentials)
) -> TenantMemorySwitch:
    """Whether the tenant's users have their stated facts remembered."""
    token = set_tenant_context(_ordinary(tenant_id))
    try:
        # The tenant's switch is the same for every user; this names nobody.
        state = await get_user_memory_service().status("")
    finally:
        reset_tenant_context(token)
    return TenantMemorySwitch(enabled=state.tenant_enabled)


@admin_router.put(
    "/{tenant_id}/user-memory",
    response_model=TenantMemorySwitch,
    responses=problem_responses(400, 401, 422),
)
async def set_tenant_switch(
    tenant_id: TenantId,
    body: TenantMemorySwitch,
    admin: str = Depends(verify_credentials),
) -> TenantMemorySwitch:
    """Switch the feature on or off for a tenant.

    Turning it on starts processing personal data: tell the tenant's users
    first. Turning it off stops learning and use at once; what is stored stays
    visible to its owners and expires as usual.
    """
    token = set_tenant_context(_ordinary(tenant_id))
    try:
        await get_user_memory_service().set_tenant_enabled(body.enabled, by=admin)
        await get_audit_logger().log(
            AuditEventType.CONFIG_CHANGE,
            resource=f"tenant:{tenant_id}",
            action="user_memory_enabled" if body.enabled else "user_memory_disabled",
            details={"by": admin},
        )
    finally:
        reset_tenant_context(token)
    return body


def _ordinary(tenant_id: str) -> str:
    """``tenant_id``, refused when it is the framework's own."""
    if is_reserved_tenant(tenant_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This tenant id is reserved.",
        )
    return tenant_id
