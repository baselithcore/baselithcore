"""Prompt-catalog admin API.

Operator surface for durable prompt management: list the registry's names,
versions and labels; register a new prompt version; promote a label. Writes
go through the process-wide :class:`~baselith.core.prompts.sync.PromptSynchronizer`,
so they persist to the durable backend and reach every replica on its next
refresh — without a configured synchronizer (``BASELITH_PROMPT_SYNC``) the
write endpoints refuse with 503, because a promotion that silently stays
replica-local is a footgun. Reads are always served from the local registry.

Protected by the same admin Basic Auth as the admin router.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StringConstraints

from baselith.core.api.pagination import PageParams, page_params, paginated
from baselith.core.observability.logging import get_logger
from baselith.core.prompts.registry import get_prompt_registry
from baselith.core.prompts.sync import PromptSynchronizer, get_prompt_synchronizer
from baselith.core.prompts.types import PromptNotFoundError, PromptVersion
from baselith.plugins.api_routers.routes.admin import verify_credentials
from baselith.plugins.api_routers.schemas import (
    PromptLabelPromoted,
    PromptPage,
    PromptVersionRegistered,
    problem_responses,
)

logger = get_logger(__name__)

router = APIRouter(
    prefix="/prompts",
    tags=["prompts"],
    dependencies=[Depends(verify_credentials)],
)


class PromptVersionIn(BaseModel):
    """Payload for registering one prompt version."""

    version: str = Field(min_length=1, max_length=100)
    template: str = Field(min_length=1, max_length=200_000)
    description: str | None = Field(default=None, max_length=2000)
    labels: list[Annotated[str, StringConstraints(min_length=1, max_length=100)]] = (
        Field(default_factory=list, max_length=50)
    )
    variables: list[Annotated[str, StringConstraints(min_length=1, max_length=200)]] = (
        Field(default_factory=list, max_length=200)
    )


class LabelIn(BaseModel):
    """Payload for promoting a label to a version."""

    version: str = Field(min_length=1, max_length=100)


def _require_synchronizer() -> PromptSynchronizer:
    synchronizer = get_prompt_synchronizer()
    if synchronizer is None:
        raise HTTPException(
            status_code=503,
            detail="Prompt sync is disabled (set BASELITH_PROMPT_SYNC=postgres); "
            "writes would stay replica-local.",
        )
    return synchronizer


@router.get("", response_model=PromptPage, responses=problem_responses(400, 401, 422))
async def list_prompts(page: PageParams = Depends(page_params)) -> dict[str, Any]:
    """List registered prompts with their versions and labels.

    Paginated over the sorted prompt names; ``total`` counts every prompt,
    ``count`` the ones on this page.
    """
    registry = get_prompt_registry()
    store = registry.store
    names = sorted(store.names())
    body = paginated(
        names,
        page,
        key="prompts",
        serialize=lambda name: {
            "name": name,
            "versions": [pv.version for pv in store.versions(name)],
            "labels": store.labels(name),
        },
    )
    return {**body, "total": len(names)}


@router.post(
    "/{name}/versions",
    status_code=201,
    response_model=PromptVersionRegistered,
    responses=problem_responses(401, 409, 422, 503),
)
async def register_version(
    name: str,
    payload: PromptVersionIn,
    actor: str = Depends(verify_credentials),
) -> dict[str, Any]:
    """Register (and persist) a new version of ``name``.

    A version is immutable once registered: posting the same ``name`` and
    ``version`` with different text answers ``409`` (register a new version and
    promote the label instead). Re-posting identical text is accepted.
    """
    synchronizer = _require_synchronizer()
    version = PromptVersion(
        name=name,
        version=payload.version,
        template=payload.template,
        description=payload.description,
        labels=set(payload.labels),
        variables=payload.variables,
    )
    await synchronizer.push_version(version, actor=actor)
    logger.info(
        "prompt_version_registered",
        extra={"prompt": version.key(), "labels": sorted(version.labels)},
    )
    return {"name": name, "version": payload.version, "checksum": version.checksum}


@router.post(
    "/{name}/labels/{label}",
    response_model=PromptLabelPromoted,
    responses=problem_responses(401, 404, 422, 503),
)
async def promote_label(
    name: str,
    label: str,
    payload: LabelIn,
    actor: str = Depends(verify_credentials),
) -> dict[str, Any]:
    """Point ``label`` at an existing version of ``name`` (durable promote)."""
    synchronizer = _require_synchronizer()
    try:
        await synchronizer.push_label(name, label, payload.version, actor=actor)
    except PromptNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    logger.info(
        "prompt_label_promoted",
        extra={"prompt": f"{name}@{payload.version}", "label": label},
    )
    return {"name": name, "label": label, "version": payload.version}


__all__ = ["router"]
