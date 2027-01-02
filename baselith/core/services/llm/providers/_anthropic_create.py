"""One whole reply from Anthropic: read as a stream, resumed on ``pause_turn``.

Split out of ``anthropic_provider`` for the module size cap. The provider's
``_create`` delegates here.

The caller gets the finished message, but the request asks for a stream. The
read timeout (``LLM_REQUEST_TIMEOUT``) counts the silence between two reads, and
a non-streamed reply is one long silence: a turn that took longer than the
timeout to write was cut off, billed, and sent again by the retry layer until
the attempts ran out. A stream keeps data coming (the API pings while the model
thinks), so the timeout measures a server that stopped answering and nothing
else. What bounds a turn that never ends is :func:`_turn_ceiling`.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger
from baselith.core.resilience.dependency_timeout import restart_dependency_timeout
from baselith.core.services.llm.exceptions import LLMProviderError, describe_exception
from baselith.core.services.llm.providers._anthropic_response import require_complete
from baselith.core.services.llm.stop_reasons import (
    MAX_PAUSE_TURN_CONTINUATIONS,
    is_paused,
)
from baselith.core.services.llm.usage import Usage, reported_model

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.services.llm.providers.anthropic_provider import (
        AnthropicProvider,
    )

logger = get_logger(__name__)

__all__ = ["create_with_continuation"]


#: Every turn gets at least this long to be written.
_MIN_TURN_SECONDS = 600.0
#: The vendor SDK's own estimate for a long output: an hour for 128K tokens.
_SECONDS_PER_OUTPUT_TOKEN = 3600.0 / 128_000


def _turn_ceiling(request: dict[str, Any], request_timeout: float) -> float:
    """Seconds after which a turn still being written is given up."""
    max_tokens = request.get("max_tokens")
    expected = (max_tokens if isinstance(max_tokens, int) else 0) * (
        _SECONDS_PER_OUTPUT_TOKEN
    )
    return max(_MIN_TURN_SECONDS, request_timeout, expected)


async def _whole_message(api: Any, request: dict[str, Any], ceiling: float) -> Any:
    """Send ``request`` as a stream and return the message it adds up to.

    Raises:
        LLMConnectionError: The stream ended before the turn did.
        LLMProviderError: The turn was still being written after ``ceiling``
            seconds. Not a timeout class, so it is not retried: the same request
            would take as long, and be billed, again.
    """
    try:
        async with asyncio.timeout(ceiling) as limit, api.stream(**request) as stream:
            async for _event in stream:
                restart_dependency_timeout()
            return require_complete(await stream.get_final_message())
    except TimeoutError:
        if not limit.expired():
            raise
        raise LLMProviderError(
            "Anthropic was still writing the answer when its time ran out"
        ) from None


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
        create_kwargs: Fully-shaped Messages API request.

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
    ceiling = _turn_ceiling(create_kwargs, provider._request_timeout)
    messages = list(create_kwargs.get("messages") or [])
    blocks: list[Any] = []
    usage = Usage()
    response: Any = None
    #: The last response that asked to be resumed; the answer a failed
    #: continuation falls back to (always set once turn > 0).
    paused_response: Any = None

    for turn in range(MAX_PAUSE_TURN_CONTINUATIONS + 1):
        try:
            response = await _whole_message(
                api, {**create_kwargs, "messages": messages, **extra}, ceiling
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
        usage = usage.merge(
            Usage.from_anthropic(
                getattr(response, "usage", None), model=reported_model(response)
            )
        )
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
