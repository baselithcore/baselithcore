"""Audit records for the text behind a prompt version.

A label moving to another version is a decision and is recorded where it is made
(:meth:`~baselith.core.prompts.registry.PromptRegistry.promote`). The text behind
a version is a decision too: ``production`` pointing at ``greet@2`` means every
replica renders what ``greet@2`` says, so a write that changed that text, or
tried to, has to leave a record with the same shape: before, after, who, why.
The records carry checksums, never the text: a prompt can hold anything.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from baselith.core.observability.audit import AuditEventType
from baselith.core.observability.logging import get_logger
from baselith.core.observability.self_modify import audit_self_modification

if TYPE_CHECKING:
    from baselith.core.prompts.registry import PromptStore

logger = get_logger(__name__)

__all__ = ["content_changed", "refused_overwrite"]


def _labels_on(store: PromptStore, name: str, version: str) -> list[str]:
    return sorted(
        label for label, target in store.labels(name).items() if target == version
    )


def _record(
    event: AuditEventType,
    name: str,
    version: str,
    before: str,
    after: str,
    *,
    actor: str | None,
    reason: str,
    details: Mapping[str, object],
    success: bool,
) -> None:
    """Write one record; never raises (auditing must not change the decision)."""
    try:
        audit_self_modification(
            event,
            resource=f"prompt:{name}",
            action="prompt.content",
            before=f"{name}@{version}#{before}",
            after=f"{name}@{version}#{after}",
            reason=reason,
            actor=actor,
            details={"version": version, **details},
            success=success,
        )
    except Exception:  # silent-ok: audit never blocks the decision it records
        logger.debug("prompt_content_audit_failed", exc_info=True)


def refused_overwrite(
    store: PromptStore,
    name: str,
    version: str,
    stored: str,
    offered: str,
    *,
    actor: str | None,
    via: str,
) -> None:
    """Record that a write over ``name@version`` with other content was refused.

    Args:
        store: The store holding the version (to name the labels that point at it).
        name: Prompt name.
        version: The version that was to be overwritten.
        stored: Checksum of the text that stands.
        offered: Checksum of the text that was refused.
        actor: Who wrote; ``None`` takes the user bound to the request.
        via: The write path (``"register"``, ``"push_version"``).
    """
    labels = _labels_on(store, name, version)
    _record(
        AuditEventType.SELF_MODIFY_REJECT,
        name,
        version,
        stored,
        offered,
        actor=actor,
        reason=(
            f"refused: {name}@{version} already exists with other content"
            + (f" and is labelled {labels}" if labels else "")
        ),
        details={"labels": labels, "via": via},
        success=False,
    )


def content_changed(
    store: PromptStore,
    name: str,
    version: str,
    before: str,
    after: str,
    *,
    actor: str | None,
    via: str,
) -> None:
    """Record that the text behind ``name@version`` changed.

    Only a version a label points at is a change of decision and is audited; any
    other is logged.

    Args:
        store: The store holding the version.
        name: Prompt name.
        version: The version whose text changed.
        before: Checksum of the text that stood.
        after: Checksum of the text that stands now.
        actor: Who or what changed it (``"system:prompt-sync"`` for an import).
        via: How it arrived.
    """
    labels = _labels_on(store, name, version)
    logger.warning(
        "prompt_content_changed",
        extra={"prompt": f"{name}@{version}", "labels": labels, "via": via},
    )
    if not labels:
        return
    _record(
        AuditEventType.SELF_MODIFY_APPLY,
        name,
        version,
        before,
        after,
        actor=actor,
        reason=f"the text behind {name}@{version} changed; labelled {labels}",
        details={"labels": labels, "via": via},
        success=True,
    )
