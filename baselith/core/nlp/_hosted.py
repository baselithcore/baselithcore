"""An embedder whose model is a paid API: what its calls cost and report."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from baselith.core.utils.concurrency import run_inference

if TYPE_CHECKING:
    from baselith.core.services.inference._metering import MeteredEmbedding

__all__ = [
    "HOSTED_EMBEDDING_SYSTEM",
    "inference",
    "new_metered_embedding",
    "record_hosted_usage",
]

#: ``gen_ai.provider.name`` of a paid embedding API. They all speak the OpenAI
#: protocol, and the conventions name a compatible API by the client it is
#: called with.
HOSTED_EMBEDDING_SYSTEM = "openai"


def new_metered_embedding(billed_as: str | None) -> MeteredEmbedding | None:
    """The booking of one embedding request; ``None`` when it costs nothing."""
    if billed_as is None:
        return None
    from baselith.core.services.inference._metering import MeteredEmbedding

    return MeteredEmbedding(billed_as)


def inference(
    encode: Callable[..., Any],
    metered: MeteredEmbedding | None,
    options: dict[str, Any],
) -> Callable[[str | list[str]], Awaitable[Any]]:
    """The call that runs the blocking *encode* on the inference pool.

    Args:
        encode: The model's encode method.
        metered: Books each run, for a paid API.
        options: Keyword arguments for *encode*.
    """

    async def infer(texts: str | list[str]) -> Any:
        async def run() -> Any:
            return await run_inference(lambda: encode(texts, **options))

        if metered is None:
            return await run()
        # The pool thread cannot be stopped: the API answers and bills even when
        # the caller is cancelled, so the booking outlives the caller too.
        from baselith.core.services.llm.usage_sinks import finish_ledger_write

        vectors: list[Any] = []

        async def run_and_book() -> None:
            vectors.append(await metered.run(run))

        await finish_ledger_write(run_and_book())
        return vectors[0]

    return infer


def record_hosted_usage(
    span: Any, metered: MeteredEmbedding, elapsed: float
) -> int | None:
    """Write the request's metered usage on its span and the metrics.

    Args:
        span: The embedding span.
        metered: The request's booking.
        elapsed: Seconds the request took.

    Returns:
        int | None: The billed tokens; ``None`` when every text was cached.
    """
    from baselith.core.services.llm._accounting import set_usage_span_attributes
    from baselith.core.services.llm._telemetry import record_genai_metrics

    usage = metered.usage
    if usage is not None:
        set_usage_span_attributes(span, usage)
    tokens = usage.input_tokens if usage is not None else 0
    record_genai_metrics(
        HOSTED_EMBEDDING_SYSTEM,
        metered.model,
        input_tokens=tokens,
        duration_seconds=elapsed,
        operation="embeddings",
    )
    return tokens or None
