"""
Workflow Response Orchestration.

Handles the final stages of the chat workflow, including clarification requests
and answer generation via LLM integration.
"""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from baselith.core.chat.agent_state import AgentState
from baselith.core.chat.prompt import build_prompt
from baselith.core.config import get_llm_config
from baselith.core.observability import telemetry
from baselith.core.observability.logging import get_logger
from baselith.core.services.llm import get_llm_service

logger = get_logger(__name__)


def _answer_model() -> str:
    """The configured answer model, read per call so a config reload applies.

    Frozen at import it ignored every later change of ``LLM_MODEL`` (a
    ``reset_llm_config`` in tests, a hot reload) for the life of the process.
    """
    return get_llm_config().model


if TYPE_CHECKING:
    from baselith.core.chat.service import ChatService


class Clarifier:
    """Handle clarification responses when the RAG pipeline cannot answer."""

    def __init__(self, service: ChatService) -> None:
        self.service = service

    def request_clarification(
        self,
        state: AgentState,
        *,
        message_builder: Any | None = None,
    ) -> None:
        """
        Transitions the agent state to a clarification response.

        Args:
            state: The current agent state to modify.
            message_builder: Optional custom function to compose the clarification string.
        """
        telemetry.increment("clarification.triggered")
        if state.clarification_reason:
            telemetry.increment(f"clarification.{state.clarification_reason}")
            state.log(f"clarification:reason={state.clarification_reason}")
        telemetry.increment("answers.clarification")
        builder = message_builder or self._compose_clarification_message
        message = builder(state)
        state.answer = message
        state.done = True
        state.next_action = ""

    def _compose_clarification_message(self, state: AgentState) -> str:
        query_snippet = (state.user_query or state.request.query or "").strip()
        base_message = "I couldn't find enough information in the indexed documents"
        if query_snippet:
            base_message = f'{base_message} for the question "{query_snippet}".'
        else:
            base_message = f"{base_message}."

        tips: list[str] = [
            "add details about the department, project, or time period you're referring to",
            "specify the file name, document name, or a distinctive keyword",
            "describe the goal or problem you're trying to solve",
        ]

        if state.history_text:
            tips.append(
                "refer to a previous part of the conversation that you consider relevant"
            )

        suggestions = "\n".join(f"- {tip}" for tip in tips)
        return f"{base_message}\n\nYou can help me by:\n{suggestions}"


class ResponseGenerator:
    """LLM prompt orchestration and final answer formatting."""

    def __init__(
        self,
        service: ChatService,
        *,
        build_prompt_fn: Any = build_prompt,
        generate_response_fn: Any | None = None,
        generate_response_stream_fn: Any | None = None,
    ) -> None:
        self.service = service
        self.build_prompt_fn = build_prompt_fn
        # Use provided function or get from LLM service
        self.generate_response_fn = (
            generate_response_fn or get_llm_service().generate_response
        )
        self.generate_response_stream_fn = (
            generate_response_stream_fn or get_llm_service().generate_response_stream
        )

    async def generate_answer(self, state: AgentState) -> None:
        """
        Orchestrates prompt building and synchronous LLM response generation.

        Args:
            state: The current agent state to populate with the LLM answer.
        """
        prompt = self.build_prompt_fn(
            state.user_query,
            state.context,
            state.history_text,
            project_plan=state.plugin_data.get("project_plan"),
        )
        if hasattr(
            self.generate_response_fn, "__await__"
        ) or inspect.iscoroutinefunction(self.generate_response_fn):
            state.answer = await self.generate_response_fn(
                prompt, model=_answer_model()
            )  # type: ignore[misc]
        else:
            import asyncio

            state.answer = await asyncio.to_thread(
                self.generate_response_fn, prompt, model=_answer_model()
            )
        await self._store_answer_in_cache(state)
        state.next_action = "finalize_answer"

    async def generate_answer_stream(self, state: AgentState) -> AsyncIterator[str]:
        """Generates answer using streaming, yielding chunks."""
        prompt = self.build_prompt_fn(
            state.user_query,
            state.context,
            state.history_text,
            project_plan=state.plugin_data.get("project_plan"),
        )

        full_answer = []
        import inspect

        if inspect.isasyncgenfunction(self.generate_response_stream_fn):
            from baselith.core.services.llm._closing import closing_stream

            answer = self.generate_response_stream_fn(prompt, model=_answer_model())
            async with closing_stream(answer):
                async for chunk in answer:
                    full_answer.append(chunk)
                    yield chunk
        else:
            # Sync iterator — bridge it through a worker thread and a queue so
            # chunks flush as they are produced. Materializing the generator
            # with list() first would keep the event loop free but degrade
            # time-to-first-token to full-generation latency, which defeats the
            # point of streaming. Mirrors the HuggingFace provider's bridge.
            import asyncio

            loop = asyncio.get_running_loop()
            # Unbounded queue: worst case it holds what the previous
            # list-materializing implementation always held. ``None`` marks
            # normal completion; exceptions are forwarded and re-raised.
            queue: asyncio.Queue[str | BaseException | None] = asyncio.Queue()

            def _produce() -> None:
                try:
                    # Guarded by the isasyncgenfunction check above: on this
                    # branch the callable returns a plain sync iterator.
                    for chunk in self.generate_response_stream_fn(  # type: ignore[union-attr]
                        prompt, model=_answer_model()
                    ):
                        loop.call_soon_threadsafe(queue.put_nowait, chunk)
                except BaseException as exc:  # forwarded to the consumer
                    loop.call_soon_threadsafe(queue.put_nowait, exc)
                else:
                    loop.call_soon_threadsafe(queue.put_nowait, None)

            # A consumer that stops early abandons the queue; the sync generator
            # cannot be cancelled mid-flight, so the worker runs to completion
            # in the background exactly as it did before.
            loop.run_in_executor(None, _produce)

            while True:
                item = await queue.get()
                if item is None:
                    break
                if isinstance(item, BaseException):
                    raise item
                full_answer.append(item)
                yield item

        state.answer = "".join(full_answer)
        await self._store_answer_in_cache(state)
        state.next_action = "finalize_answer"

    async def _store_answer_in_cache(self, state: AgentState) -> None:
        """Persist the generated answer under the key computed by check_cache.

        Until this writer existed the response cache had readers but no
        writers, so every lookup was a guaranteed miss. Keyed on
        ``(normalized_query, context_hash)`` — a repeat of the same question
        over the same retrieved context now skips LLM generation entirely
        (retrieval still runs: the context hash is part of the key precisely
        so a changed corpus can never serve a stale answer). Best-effort:
        a cache failure never fails the request.
        """
        cache = getattr(self.service, "response_cache", None)
        cache_key = getattr(state, "cache_key", None)
        if cache is not None and state.answer and cache_key is not None:
            try:
                await cache.set(cache_key, state.answer)
            except Exception:
                logger.warning("response_cache_store_failed", exc_info=True)

        await self._store_answer_in_precheck_cache(state)

    async def _store_answer_in_precheck_cache(self, state: AgentState) -> None:
        """Mirror the answer into the opt-in pre-retrieval cache.

        Written from the same place as the response cache so the two layers
        can never disagree about what the answer for this turn was. Populated
        only when it is actually safe and useful to replay the answer without
        re-retrieving:

        * the layer is enabled (``precheck_cache`` is not ``None``);
        * ``check_precheck_cache`` computed a key for this request — which
          also means a corpus version was readable;
        * the answer was grounded in a non-empty retrieved context. Caching an
          ungrounded "I couldn't find anything" reply would pin that miss for
          the whole TTL and keep serving it after the very document the user
          asked about gets indexed.

        Best-effort: a cache failure never fails the request.
        """
        cache = getattr(self.service, "precheck_cache", None)
        key = getattr(state, "precheck_cache_key", None)
        if cache is None or key is None or not state.answer:
            return
        if not state.context.strip():
            return
        try:
            await cache.set(key, state.answer)
        except Exception:
            logger.warning("precheck_cache_store_failed", exc_info=True)

    def finalize_answer(self, state: AgentState) -> None:
        """
        Performs final state transitions and telemetry recording after answer generation.

        Args:
            state: The current agent state to finalize.
        """
        answer = state.answer

        if isinstance(answer, str):
            # Legacy: answer = self.service._finalize_answer_state(state, answer)
            # RAGAgent/Orchestrator now handle final composition.
            pass
        telemetry.increment("answers.generated")

        state.done = True
        state.next_action = ""


__all__ = ["Clarifier", "ResponseGenerator"]
