"""Conversation memory on the live chat path.

``ChatRequest.conversation_id`` used to reach the orchestrator and stop there:
no handler read it and nothing wrote a turn, so every request was the first of
its conversation. These helpers load the prior turns before orchestration and
record the new one after it, for both the blocking and the streaming route.

The storage key binds the client-supplied ``conversation_id`` to the
authenticated user. The history cache is already tenant-scoped
(``baselith.core.chat.dependencies``), but inside one tenant an id chosen by the client
— ``"1"``, a replayed id — would otherwise hand one user's conversation to
another as prompt context.

"The authenticated user" is the bound user context or, where there is none, the
user of the bound :class:`~baselith.core.auth.principal.AgentPrincipal`. A queued
agent run has only the latter: its job metadata carries the principal but,
deliberately, no ``user_id`` (that key would rebind where a ``personal`` plugin
keeps its data), so keying on the user context alone filed every queued run under
``anonymous`` and let any two users who sent the same id share one history.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable
from typing import Any

from baselith.core.auth.principal import current_principal
from baselith.core.context import get_current_user_id
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.run_failure import RUN_ERROR_CODE_KEY
from baselith.core.services.chat.utils.history import ChatHistoryManager, HistoryTurns

logger = get_logger(__name__)

HISTORY_TEXT_KEY = "history_text"
_ANONYMOUS = "anonymous"


def _caller_id() -> str:
    """Who the conversation belongs to: the bound user, else the principal's user.

    The user context wins (it is what a request binds); the principal is the
    fallback for work that runs without one, a queued job above all. Only an
    identity that authenticated is ever bound to either, so ``anonymous`` means
    "no caller", never "a caller who chose the name".
    """
    user_id = get_current_user_id()
    if user_id:
        return user_id
    principal = current_principal()
    if principal is not None and principal.user_id:
        return principal.user_id
    return _ANONYMOUS


def conversation_key(conversation_id: str | None) -> str | None:
    """Return the storage key for ``conversation_id``, scoped to the caller.

    Args:
        conversation_id: The client-supplied conversation id.

    Returns:
        ``"<user>:<conversation_id>"``, or ``None`` when there is no id — a
        request without one is stateless by design.
    """
    if not conversation_id:
        return None
    return f"{_caller_id()}:{conversation_id}"


async def load_history(
    manager: ChatHistoryManager | None, key: str | None
) -> tuple[HistoryTurns, str]:
    """Load prior turns, degrading to none rather than failing the request."""
    if manager is None or key is None:
        return [], ""
    try:
        return await manager.load(key)
    except Exception as exc:
        logger.warning("chat_history_load_failed", error=str(exc))
        return [], ""


async def record_turn(
    manager: ChatHistoryManager | None,
    key: str | None,
    turns: HistoryTurns,
    query: str,
    answer: str,
) -> None:
    """Append the finished turn; a storage failure never fails the answer."""
    if manager is None or key is None:
        return
    try:
        await manager.append_turn(key, turns, query, answer)
    except Exception as exc:
        logger.warning("chat_history_append_failed", error=str(exc))


async def recording_stream(
    source: AsyncIterator[str],
    manager: ChatHistoryManager | None,
    key: str | None,
    turns: HistoryTurns,
    query: str,
    on_complete: Callable[[], None] | None = None,
    answered: Callable[[], bool] | None = None,
) -> AsyncIterator[str]:
    """Pass a response stream through, recording the turn once it completes.

    ``on_complete`` is called after that, and only then. ``answered`` is asked
    once the stream ended: ``False`` (its text was a failure line, a refusal or
    a pause notice, see :func:`stream_answered`) records nothing either.

    A stream the client abandons (or that raises) is not recorded: a partial
    answer stored as the assistant's turn would be replayed to the model as
    something it said.
    """
    from baselith.core.services.chat.utils.streaming import aclose_quietly

    chunks: list[str] = []
    try:
        async for chunk in source:
            if isinstance(chunk, str):
                chunks.append(chunk)
            yield chunk
    finally:
        # Closing this wrapper closes the source as well (see on_stream_end).
        await aclose_quietly(source)
    if answered is not None and not answered():
        return
    await record_turn(manager, key, turns, query, "".join(chunks))
    if on_complete is not None:
        on_complete()


def learner(query: str, conversation_id: str | None) -> Callable[[], None]:
    """What to call once ``query`` is answered, to remember what it says of its author.

    Built when the request arrives, so the message carries the time it was sent:
    a "delete all" that lands while the answer is being written wins over it.
    Calling it starts a background task, or nothing while the feature is off
    (see :mod:`baselith.core.services.user_memory.background`).
    """
    said_at = time.time()

    def _learn() -> None:
        from baselith.core.config.memory import get_user_memory_config

        if not get_user_memory_config().enabled:
            return
        from baselith.core.services.user_memory.background import schedule_learning

        schedule_learning(query, conversation_id, said_at=said_at)

    return _learn


def build_chat_memory() -> Any | None:
    """Build the orchestrator's long-term memory, as the lazy registry does.

    Gated by ``CHAT_LONG_TERM_MEMORY_ENABLED`` (default off): the loop recalls
    the caller's past exchanges before answering and writes the new one back
    after (see :mod:`baselith.core.orchestration.mixins._memory_write`). It
    gets the persistent provider and the summarizer
    ``baselith.core.bootstrap.lazy_init.initialize_memory`` uses, so memories
    outlive the process and compaction can run, plus the default embedder the
    RAG stack uses, wrapped in a :class:`~baselith.core.nlp.lazy.LazyEmbedder`
    so nothing loads until the first recall. The provider gets the same
    instance when it has none, so a recall encodes its query once for both
    tiers; without a provider the embedder ranks the in-process buffer by
    similarity instead of whole-query substring match. A construction failure
    degrades to no memory rather than failing chat.
    """
    try:
        from baselith.core.memory.manager import AgentMemory
        from baselith.core.memory.providers import build_memory_provider
        from baselith.core.nlp.lazy import LazyEmbedder
        from baselith.core.nlp.models import get_embedder
        from baselith.core.services.llm.service import get_llm_service

        # Typed Any: its async ``encode`` is what the memory layer awaits, but
        # ``EmbedderProtocol`` still describes the sync signature.
        embedder: Any = LazyEmbedder(get_embedder, None)
        provider = build_memory_provider("agent_memory")
        if provider is not None and getattr(provider, "embedder", "") is None:
            # One instance for both tiers: recall shares its query vector with
            # the provider only when the two embedders are the same object.
            provider.embedder = embedder  # type: ignore[attr-defined]
        return AgentMemory(
            provider=provider,
            embedder=embedder,
            llm_service=get_llm_service(),
        )
    except Exception as exc:
        logger.warning("chat_memory_unavailable", error=str(exc))
        return None


def is_recordable(result: dict[str, Any]) -> bool:
    """Whether an orchestrator result is a real answer worth remembering.

    An error is not, and neither is a run paused for approval: its
    ``response`` is the pause notice, not the assistant's turn.
    """
    return (
        not result.get("error")
        and not result.get("awaiting_approval")
        and bool(result.get("response"))
    )


def stream_answered(context: dict[str, Any]) -> bool:
    """:func:`is_recordable` for a stream, read from the context it ran on."""
    return not context.get(RUN_ERROR_CODE_KEY) and not context.get("awaiting_approval")


__all__ = [
    "HISTORY_TEXT_KEY",
    "build_chat_memory",
    "conversation_key",
    "is_recordable",
    "learner",
    "load_history",
    "record_turn",
    "recording_stream",
    "stream_answered",
]
