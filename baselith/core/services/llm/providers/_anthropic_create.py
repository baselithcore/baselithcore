"""``pause_turn`` continuation for the Anthropic provider's buffered calls.

Split out of ``anthropic_provider`` for the module size cap. The provider's
``_create`` delegates here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger
from baselith.core.services.llm.exceptions import describe_exception
from baselith.core.services.llm.stop_reasons import (
    MAX_PAUSE_TURN_CONTINUATIONS,
    is_paused,
)
from baselith.core.services.llm.usage import Usage

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.services.llm.providers.anthropic_provider import (
        AnthropicProvider,
    )

logger = get_logger(__name__)

__all__ = ["create_with_continuation"]


async def create_with_continuation(
    provider: AnthropicProvider,
    kwargs: dict[str, Any],
    create_kwargs: dict[str, Any],
) -> tuple[Any, list[Any], Usage]:
    """Run one turn, resuming ``pause_turn`` up to the continuation budget.

    A long-running turn can come back with ``stop_reason == "pause_turn"``
    and *no* end to the work: the API expects the conversation to be resent
    with the partial assistant content appended. Returning it as a finished
    answer silently truncates whatever the model was doing, so the loop is
    closed here — the only layer holding the wire-level message list.

    Args:
        kwargs: Caller kwargs (for betas/headers routing).
        create_kwargs: Fully-shaped request for ``messages.create``.

    A continuation that fails is NOT fatal: the turns already completed
    were billed and their content is real, so the partial answer is
    returned with ``stop_reason == "pause_turn"`` (the caller can see it is
    unfinished) instead of discarding paid-for work. A failure on the first
    call has nothing to fall back on and propagates.

    Returns:
        tuple: the final response, every content block across turns, and
        the merged usage (each continuation is billed separately).
    """
    api, extra = provider._messages_api(kwargs)
    messages = list(create_kwargs.get("messages") or [])
    blocks: list[Any] = []
    usage = Usage()
    response: Any = None
    #: The last response that asked to be resumed; the answer a failed
    #: continuation falls back to (always set once turn > 0).
    paused_response: Any = None

    for turn in range(MAX_PAUSE_TURN_CONTINUATIONS + 1):
        try:
            response = await api.create(
                **{**create_kwargs, "messages": messages}, **extra
            )
        except Exception as exc:
            if turn == 0:
                raise
            logger.warning(
                "anthropic_pause_turn_continuation_failed",
                extra={
                    "model": create_kwargs.get("model"),
                    "turn": turn,
                    "error": describe_exception(exc),
                },
            )
            return paused_response, blocks, usage
        turn_blocks = list(response.content or [])
        blocks.extend(turn_blocks)
        usage = usage.merge(Usage.from_anthropic(getattr(response, "usage", None)))
        if not is_paused(getattr(response, "stop_reason", None)):
            return response, blocks, usage
        # Held so a failed continuation can still answer with the paused
        # stop reason rather than a success the model never reached.
        paused_response = response
        messages = [*messages, {"role": "assistant", "content": turn_blocks}]

    logger.warning(
        "anthropic_pause_turn_budget_exhausted",
        extra={
            "model": create_kwargs.get("model"),
            "continuations": MAX_PAUSE_TURN_CONTINUATIONS,
        },
    )
    return response, blocks, usage
