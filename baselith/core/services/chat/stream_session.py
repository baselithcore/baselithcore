"""The streaming chat request: from a ``ChatRequest`` to a chunk stream.

Split from :mod:`baselith.core.services.chat.service` (module size cap). With
a ``run_id`` the stream is opened as a named, durable run through
:func:`~baselith.core.orchestration.stream_runs.open_stream_run`, and the
returned :class:`ChatStream` says which kind of attempt it is, so the SSE
layer can honour ``Last-Event-ID`` (see ``baselith.plugins.api_routers.routes.chat``).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.checkpoint_errors import CheckpointLeaseHeldError
from baselith.core.orchestration.run_failure import RUN_ERROR_CODE_KEY
from baselith.core.services.chat.utils.collection import exposed_collection
from baselith.core.services.chat.utils.conversation import (
    HISTORY_TEXT_KEY,
    learner,
    load_history,
    recording_stream,
    stream_answered,
)
from baselith.core.services.chat.utils.streaming import on_stream_end

if TYPE_CHECKING:
    from baselith.core.models.chat import ChatRequest
    from baselith.core.services.chat.service import ChatService

logger = get_logger(__name__)

__all__ = ["ChatStream", "open_chat_stream"]

#: ``ChatStream.mode`` of a stream that is a first attempt (see
#: :data:`baselith.core.orchestration.stream_runs.MODE_FRESH`; not imported so
#: the unnamed path stays free of the stream-run machinery).
_FRESH = "fresh"


class ChatStream:
    """A chat chunk stream that also names the run it belongs to.

    An async iterator like any other (``aclose`` closes the source); the extra
    attributes tell a framer what the chunks are.

    Attributes:
        run_id: The run, or ``None`` for one that no checkpoint store keeps.
        mode: ``fresh``, ``resumed``, ``replayed`` or ``paused`` (see
            :mod:`baselith.core.orchestration.stream_runs`). Only a
            ``replayed`` stream re-emits events a client may already hold.
        sources: The documents the answer cited, once the stream has been
            drained (see the property).
        error_code: Why the run failed, once the stream has been drained.
    """

    def __init__(
        self,
        source: AsyncIterator[str],
        *,
        run_id: str | None,
        mode: str,
        context: dict[str, Any] | None = None,
    ) -> None:
        self._source = source
        self._context = context
        self.run_id = run_id
        self.mode = mode

    @property
    def sources(self) -> list[dict[str, Any]] | None:
        """The citations the run left on its context, ``None`` when it left none.

        The chunk protocol carries text only, so a streaming handler records
        what it cited on the (mutable) orchestration context. That happens
        while the stream runs: read this after the last chunk. A replayed or
        paused run executes nothing and has none.
        """
        from baselith.core.services.chat.service import response_sources

        raw = self._context.get("sources") if self._context else None
        return response_sources(raw) or None

    @property
    def error_code(self) -> str | None:
        """The code of a run that failed or was refused, ``None`` for an answer.

        The last chunk of a failed run is a line of text like any other; this
        is what tells it apart. Read it after the last chunk.
        """
        code = self._context.get(RUN_ERROR_CODE_KEY) if self._context else None
        return code if isinstance(code, str) else None

    def __aiter__(self) -> ChatStream:
        return self

    async def __anext__(self) -> str:
        return await self._source.__anext__()

    async def aclose(self) -> None:
        """Close the underlying stream (and the run behind it)."""
        aclose = getattr(self._source, "aclose", None)
        if aclose is not None:
            await aclose()


async def open_chat_stream(
    service: ChatService, req: ChatRequest, run_id: str | None
) -> AsyncIterator[str]:
    """Body of :meth:`ChatService.handle_chat_stream_async` (see there).

    Raises:
        CheckpointLeaseHeldError: ``run_id`` names a run another executor is
            still streaming; raised before any chunk exists.
        CollectionNotExposedError: ``kb_label`` names a collection clients may
            not search.
    """
    collection = exposed_collection(req.kb_label)
    start = time.perf_counter()
    try:
        service._record_metric("chat_requests_total", route="stream")

        if not service.config.streaming_enabled:
            response = await service.handle_chat_async(req, run_id=run_id)
            if response.error:
                # Counted as a request on this route too, above.
                service._record_metric(
                    "chat_request_errors_total",
                    route="stream",
                    failure=response.error_code,
                )

            async def _single_response() -> AsyncIterator[str]:
                yield response.answer

            return ChatStream(
                _single_response(),
                run_id=run_id,
                mode=_FRESH,
                context={
                    "sources": response.sources,
                    RUN_ERROR_CODE_KEY: response.error_code,
                },
            )

        learn = learner(req.query, req.conversation_id)
        history_key = service._history_key(req)
        turns, history_text = await load_history(service.history_manager, history_key)
        context: dict[str, Any] = {
            "conversation_id": req.conversation_id,
            "rag_only": req.rag_only,
            "kb_label": collection,
            HISTORY_TEXT_KEY: history_text,
        }

        def _latency() -> None:
            # Latency on success is the whole generation, observed when the
            # consumer finishes the stream — not when it was merely built.
            service._record_metric(
                "chat_request_latency",
                route="stream",
                value=time.perf_counter() - start,
            )
            if context.get(RUN_ERROR_CODE_KEY):
                service._record_metric(
                    "chat_request_errors_total",
                    route="stream",
                    failure=context[RUN_ERROR_CODE_KEY],
                )

        def _answered() -> bool:
            return stream_answered(context)

        if run_id is None:
            # Nobody can resume this run by a key, but whoever started it can
            # stop it or attach to it, which takes an id known before it ends.
            named: dict[str, Any] = {}
            if getattr(service.agent, "checkpoint_store", None) is not None:
                named["run_id"] = f"chat-{uuid.uuid4().hex}"
            return ChatStream(
                on_stream_end(
                    recording_stream(
                        service.agent.process_stream(req.query, context, **named),
                        service.history_manager,
                        history_key,
                        turns,
                        req.query,
                        on_complete=learn,
                        answered=_answered,
                    ),
                    _latency,
                ),
                run_id=named.get("run_id"),
                mode=_FRESH,
                context=context,
            )

        from baselith.core.orchestration.stream_runs import (
            MODE_PAUSED,
            MODE_REPLAYED,
            open_stream_run,
        )

        opened = await open_stream_run(service.agent, req.query, context, run_id)
        source: AsyncIterator[str] = opened.source
        if opened.mode != MODE_PAUSED:
            # A paused run's notice is not an answer worth remembering.
            source = recording_stream(
                source,
                service.history_manager,
                history_key,
                turns,
                req.query,
                # A replayed answer is a message that was already read.
                on_complete=None if opened.mode == MODE_REPLAYED else learn,
                answered=_answered,
            )
        return ChatStream(
            on_stream_end(source, _latency),
            run_id=opened.run_id,
            mode=opened.mode,
            context=context,
        )

    except CheckpointLeaseHeldError as exc:
        service._record_metric("chat_request_errors_total", route="stream", failure=exc)
        raise
    except Exception as exc:
        service._record_metric("chat_request_errors_total", route="stream", failure=exc)
        service._record_metric(
            "chat_request_latency",
            route="stream",
            value=time.perf_counter() - start,
        )
        logger.exception("Async chat streaming pipeline failed")

        async def _error_stream() -> AsyncIterator[str]:
            yield "❌ Critical internal error during generation."

        return _error_stream()
