"""Speculative retrieval: search while the intent is still being classified.

A streamed chat turn spends its first seconds in series: the classifier decides
the intent (often an LLM call), and only then does the default handler embed
the query and search the vector store. For the common case, where the intent is
the default retrieval one, the search could have been running the whole time.

With ``CHAT_SPECULATIVE_RETRIEVAL`` on, :func:`speculative_scope` starts the
default intent's ``prefetch(query, context)`` as soon as the request arrives
(after the input guard, so a blocked query is never searched). What happens to
it is decided by the intent that comes back:

* it resolves to the handler that was prefetched: the handler claims the task
  through :func:`claim_prefetch` and awaits it instead of searching again
  (one search, never two);
* it resolves to anything else, the classifier fails, or the client goes away:
  the task is cancelled and awaited, so nothing outlives the request.

The cost of being wrong is one embedding and one search for a turn that did not
need them, which is why the switch is off by default. Requests that already
know their intent (an explicit one, ``rag_only``, a resumed run) never
speculate: there is no classification to overlap.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

from baselith.core.config.services import get_chat_config
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = ["SpeculativeRetrieval", "claim_prefetch", "speculative_scope"]


class SpeculativeRetrieval:
    """One request's in-flight prefetch, and the right to use it once."""

    __slots__ = ("claimed", "handler", "intent", "query", "task")

    def __init__(
        self, intent: str, handler: Any, query: str, task: asyncio.Task[Any]
    ) -> None:
        self.intent = intent
        self.handler = handler
        self.query = query
        self.task = task
        self.claimed = False

    def matches(self, intent: str, handler: Any) -> bool:
        """Whether the resolved dispatch is the one that was prefetched."""
        return intent == self.intent and handler is self.handler

    async def aclose(self) -> None:
        """Cancel the search if it is still running and wait for it to end.

        Safe to call more than once. A cancellation aimed at the *caller* while
        it waits here is not swallowed; the task's own cancellation, and any
        error it ended with, are (an error nobody will read is not worth a
        "never retrieved" warning at garbage collection).
        """
        if not self.task.done():
            self.task.cancel()
        await asyncio.wait({self.task})
        if not self.task.cancelled() and self.task.exception() is not None:
            logger.debug(
                "speculative_retrieval_discarded",
                extra={"error": str(self.task.exception())},
            )


#: The request's prefetch, visible to the handler that runs inside it. A context
#: variable rather than a key on the request context: that dict is captured
#: into the checkpoint and handed to plugins, and a task is neither.
_CURRENT: ContextVar[SpeculativeRetrieval | None] = ContextVar(
    "speculative_retrieval", default=None
)


def claim_prefetch(handler: object, query: str) -> asyncio.Task[Any] | None:
    """Take this request's prefetch, if it was made for ``handler`` and ``query``.

    Returns:
        The task that resolves to what ``handler.prefetch`` returns, or
        ``None`` when nothing was prefetched for this handler (flag off, other
        handler, other query, or already claimed).
    """
    spec = _CURRENT.get()
    if (
        spec is None
        or spec.claimed
        or spec.handler is not handler
        or spec.query != query
    ):
        return None
    spec.claimed = True
    return spec.task


def _enabled() -> bool:
    try:
        return bool(get_chat_config().speculative_retrieval)
    except Exception as exc:  # a broken config must not break the stream
        logger.debug("speculative_retrieval_config_unavailable error=%s", exc)
        return False


def _tenant_matches(context: dict[str, Any]) -> bool:
    """Whether the context's tenant is the ambient one (or names none).

    The search runs under the ambient tenant. A context that names another one
    is rejected by the isolation guard a moment later; searching first would
    only waste the call.
    """
    from baselith.core.context import get_current_tenant_id

    named = context.get("tenant_id")
    try:
        ambient = get_current_tenant_id()
    except Exception as exc:  # strict isolation with nothing bound: the guard decides
        logger.debug("speculative_retrieval_tenant_unbound error=%s", exc)
        return True
    return named is None or ambient is None or named == ambient


def _start(
    orchestrator: Any, query: str, context: dict[str, Any]
) -> SpeculativeRetrieval | None:
    if not _enabled():
        return None
    intent = getattr(orchestrator, "default_intent", None)
    handlers = getattr(orchestrator, "_stream_handlers", None)
    if not isinstance(intent, str) or not isinstance(handlers, dict):
        return None
    handler = handlers.get(intent)
    prefetch = getattr(handler, "prefetch", None)
    if handler is None or not inspect.iscoroutinefunction(prefetch):
        return None
    may_prefetch = getattr(handler, "may_prefetch", None)
    if callable(may_prefetch) and may_prefetch(query, context) is False:
        return None  # the handler says this turn's search is not free to waste
    if not _tenant_matches(context):
        return None
    task = asyncio.get_running_loop().create_task(
        prefetch(query, dict(context)), name="speculative-retrieval"
    )
    return SpeculativeRetrieval(intent, handler, query, task)


def _start_safely(
    orchestrator: Any, query: str, context: dict[str, Any]
) -> SpeculativeRetrieval | None:
    """:func:`_start`, which can never fail the request: it is only an optimisation."""
    try:
        return _start(orchestrator, query, context)
    except Exception as exc:
        logger.debug("speculative_retrieval_not_started error=%s", exc)
        return None


@asynccontextmanager
async def speculative_scope(
    orchestrator: Any, query: str, context: dict[str, Any], *, active: bool
) -> AsyncIterator[SpeculativeRetrieval | None]:
    """Run the default handler's prefetch for the duration of the block.

    Args:
        orchestrator: Supplies ``default_intent`` and the stream handlers.
        query: The user query.
        context: The request context (copied for the prefetch).
        active: ``False`` when the intent is already known; nothing starts.

    Yields:
        The in-flight prefetch, or ``None`` when speculation is off or not
        applicable. On exit, whatever is still running is cancelled and awaited
        — on a normal end, an error, a cancellation and a closed stream alike.
    """
    spec = _start_safely(orchestrator, query, context) if active else None
    token = _CURRENT.set(spec) if spec is not None else None
    try:
        yield spec
    finally:
        if token is not None:
            try:
                _CURRENT.reset(token)
            except ValueError:
                # Closed from another context (a client disconnect finalised by
                # a different task): the binding died with the context that set it.
                pass
        if spec is not None:
            await spec.aclose()
