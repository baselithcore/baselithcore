"""Streaming twin of the standard RAG handler.

Same retrieval pipeline as :class:`~baselith.core.orchestration.handlers.rag.StandardRagHandler`
(delegated to it, so the two paths cannot drift), but the generation stage
streams tokens from ``LLMService.generate_response_stream`` instead of
awaiting the full completion — registered as the ``StreamHandler`` for the
default ``qa_docs`` intent so ``Orchestrator.process_stream`` delivers real
token streaming end-to-end.

Streaming trade-off: the chunk protocol carries text only, so the citation
descriptors (same dicts as the non-streaming ``sources``) are exposed on the
mutable orchestration context (``context["sources"]``) rather than in the
return value. The ``/chat/stream`` route forwards them as one ``sources``
frame, only to a client that sends ``X-Baselith-Stream-Events: sources``
(:mod:`baselith.core.chat.stream_sources`). The groundedness rail does not run
on streamed answers, so no grounding context is handed over here.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import Any

from baselith.core.orchestration.handlers.rag import (
    RAG_NOT_FOUND_MESSAGE,
    StandardRagHandler,
    _history_of,
    build_rag_sources,
    note_retrieved,
    rag_system_prompt,
    user_memories_of,
)
from baselith.core.orchestration.mixins._speculative import claim_prefetch


class StandardRagStreamHandler:
    """StreamHandler for 'qa_docs': retrieve, then stream the LLM answer."""

    #: The prompt is built from retrieved chunks and the chat history; recalled
    #: long-term memory is never read, so the orchestrator skips the recall.
    consumes_memory_context = False

    def __init__(
        self,
        vector_store: Any | None = None,
        llm_service: Any | None = None,
        config: Any | None = None,
        embedder: Any | None = None,
        rag_handler: StandardRagHandler | None = None,
    ) -> None:
        """
        Initialize the streaming RAG handler.

        Args:
            vector_store: Optional vector store service (lazy-loaded if None).
            llm_service: Optional LLM service (lazy-loaded if None).
            config: Optional chat configuration (lazy-loaded if None).
            embedder: Optional embedding service (lazy-loaded if None).
            rag_handler: Optional pre-built retrieval delegate; when given it
                wins over the individual service arguments.
        """
        self._rag = rag_handler or StandardRagHandler(
            vector_store=vector_store,
            llm_service=llm_service,
            config=config,
            embedder=embedder,
        )

    def may_prefetch(self, query: str, context: dict[str, Any]) -> bool:
        """Whether a speculative retrieval for ``query`` is free of a model call.

        A follow-up under ``CHAT_QUERY_CONDENSATION=llm`` is not: its search
        text is written by a model, and a prefetch that the request then
        cancels would have paid for that call for nothing. The retrieval
        simply starts when the handler runs.
        """
        # A custom retrieval delegate that predates the check never rewrites.
        costs_a_call = getattr(self._rag, "rewrites_with_llm", None)
        return not (callable(costs_a_call) and costs_a_call(query, context) is True)

    async def prefetch(
        self, query: str, context: dict[str, Any]
    ) -> tuple[list[Any], str, list[dict[str, Any]]]:
        """Retrieve ahead of :meth:`handle` (``CHAT_SPECULATIVE_RETRIEVAL``).

        Exactly the retrieval :meth:`handle` would do, started before the
        intent is known. The orchestrator awaits it as a task and
        :meth:`handle` takes its result instead of searching again, or cancels
        it when the request turns out to need another handler.

        Returns:
            ``(results, context_text, sources)``, as the retrieval delegate does.
        """
        return await self._rag.retrieve(query, context)

    async def _retrieve(
        self, query: str, context: dict[str, Any]
    ) -> tuple[list[Any], str, list[dict[str, Any]]]:
        """The prefetched retrieval when this request made one, else a fresh one."""
        task = claim_prefetch(self, query)
        if task is not None:
            try:
                prefetched: tuple[list[Any], str, list[dict[str, Any]]] = await task
                return prefetched
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if (
                    current is not None and current.cancelling()
                ) or not task.cancelled():
                    raise
                # The prefetch was cancelled by someone else: search normally.
        return await self._rag.retrieve(query, context)

    async def handle(
        self, query: str, context: dict[str, Any]
    ) -> AsyncGenerator[str, None]:
        """Stream the RAG answer for *query* chunk by chunk.

        Args:
            query: The user question.
            context: Execution context (``kb_label`` filters the collection);
                mutated with ``sources`` after retrieval.

        Yields:
            Response text chunks as the LLM produces them.
        """
        # A failed retrieval raises: the stream's loop records the run as failed
        # and writes the one failure line every stream uses.
        results, context_text, sources = await self._retrieve(query, context)
        note_retrieved(context, results)

        if not results:
            yield RAG_NOT_FOUND_MESSAGE
            return

        # The stream protocol yields text only; surface citations to callers
        # that hold the (mutable) orchestration context. Already one entry per
        # document (dicts: a ``set`` round trip would raise).
        context["sources"] = sources

        about_user = user_memories_of(context)
        from baselith.core.orchestration.handlers.rag_fitting import RagRequest
        from baselith.core.reasoning.overflow_recovery import OverflowRetry
        from baselith.core.services.llm._closing import closing_stream
        from baselith.core.services.llm.errors import LLMContextOverflowError

        retry = OverflowRetry(
            RagRequest(results, context_text, query, _history_of(context), about_user),
            RagRequest.shorter,
        )
        started = False
        while True:
            answer = self._rag.llm_service.generate_response_stream(
                prompt=await retry.request.prompt(),
                system_prompt=rag_system_prompt(about_user),
            )
            try:
                async with closing_stream(answer):
                    async for chunk in answer:
                        started = True
                        yield chunk
                return
            except LLMContextOverflowError as refusal:
                if started:
                    raise  # text already shown cannot be taken back
                retry.shorten(refusal)
                # Cite what the model reads, not what was left out.
                context["sources"] = build_rag_sources(retry.request.results)


__all__ = ["StandardRagStreamHandler"]
