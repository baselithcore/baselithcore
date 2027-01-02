"""How the facts known about a user reach a prompt.

The facts are the user's own words turned into sentences, and still text no
operator wrote: a user who pasted a page may have had a sentence of it learned.
They go through the same scan and the same untrusted envelope as documents and
recalled conversations.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any, Final

from baselith.core.config.memory import get_user_memory_config
from baselith.core.observability.logging import get_logger
from baselith.core.services.user_memory.types import UserMemory

logger = get_logger(__name__)

__all__ = ["USER_MEMORY_KEY", "inject_user_memories", "render_user_memories"]

#: Context key that holds the rendered block. Listed among the keys a checkpoint
#: never captures: a stored run must not keep a copy of what the user deletes.
USER_MEMORY_KEY: Final = "user_memories"

#: Envelope ``tool`` attribute.
_SOURCE: Final = "user_memory"

#: Longest the lookup may hold a request back. It is one indexed read.
_TIMEOUT_SECONDS: Final = 2.0


def render_user_memories(memories: Sequence[UserMemory]) -> str:
    """The facts as one scanned, enveloped list; ``""`` when there are none."""
    if not memories:
        return ""
    from baselith.core.guardrails.indirect import scan_external_content
    from baselith.core.orchestration.tool_output import wrap_untrusted

    lines = [f"- {memory.content}" for memory in memories]
    return wrap_untrusted(
        scan_external_content("\n".join(lines), source=_SOURCE), source=_SOURCE
    )


async def inject_user_memories(context: dict[str, Any]) -> None:
    """Put what is known about the caller on ``context``, when anything may be.

    A failure or a slow store leaves the request without memories, never without
    an answer.
    """
    context.pop(USER_MEMORY_KEY, None)
    if not get_user_memory_config().enabled:
        return
    from baselith.core.services.user_memory.owner import current_owner

    owner = current_owner()
    if owner is None:
        return
    try:
        from baselith.core.services.user_memory.service import get_user_memory_service

        memories = await asyncio.wait_for(
            get_user_memory_service().recall(owner), timeout=_TIMEOUT_SECONDS
        )
        block = render_user_memories(memories)
    except Exception as exc:
        logger.warning("user_memory_recall_failed", extra={"error": type(exc).__name__})
        return
    if block:
        from baselith.core.orchestration.step_record import note_references

        context[USER_MEMORY_KEY] = block
        note_references(context, "user_memories", [(m.id, None) for m in memories])
