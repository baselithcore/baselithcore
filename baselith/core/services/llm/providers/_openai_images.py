"""Image generation for the OpenAI provider.

Split out of ``openai_provider`` for the module size cap: images share the
client and the error taxonomy with chat, and nothing else — no prompt
shaping, no tool calling. The call is booked through
:mod:`baselith.core.services.llm.side_calls`.
"""

from __future__ import annotations

from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.services.llm.errors import map_provider_exception
from baselith.core.services.llm.exceptions import LLMProviderError, describe_exception
from baselith.core.services.llm.images import GeneratedImage, decode_image_payload
from baselith.core.services.llm.providers._openai_responses_result import (
    usage_from_response,
)
from baselith.core.services.llm.side_calls import metered_call
from baselith.core.services.llm.usage import reported_model

logger = get_logger(__name__)

__all__ = ["DEFAULT_IMAGE_MODEL", "DEFAULT_IMAGE_SIZE", "generate_image"]

# What the vendor names as the replacement of ``gpt-image-1``, which it shut down
# on 2026-10-23 (https://developers.openai.com/api/docs/deprecations).
DEFAULT_IMAGE_MODEL = "gpt-image-2.5-sunburst"
# Landscape by default: every consumer so far wants a cover, not a square.
DEFAULT_IMAGE_SIZE = "1536x1024"


async def generate_image(
    client: Any,
    prompt: str,
    *,
    model: str | None = None,
    size: str | None = None,
    quality: str | None = None,
    **kwargs: Any,
) -> GeneratedImage:
    """Generate one image and return its bytes.

    Args:
        client: The initialised AsyncOpenAI client.
        prompt: The whole brief for the image.
        model: Image model; ``DEFAULT_IMAGE_MODEL`` when None.
        size: Provider size string; a landscape cover when None.
        quality: Quality tier (``low``/``medium``/``high`` for the GPT image
            models, plus ``xhigh``/``max`` from 2.5 on). Omitted from the
            request when None, because the accepted values differ per model
            and the API rejects unknown ones.
        **kwargs: Passthrough parameters.

    Returns:
        The decoded image and the model that produced it.

    Raises:
        LLMProviderError: The API refused the request, or returned a payload
            with no image in it.
        CostBudgetExceededError: The tenant has no budget left.
        BudgetExceededError: The image put the request over its budget.
    """
    chosen = model or DEFAULT_IMAGE_MODEL
    if quality is not None:
        kwargs["quality"] = quality
    async with metered_call("openai", chosen, operation="generate_content") as call:
        try:
            response = await client.images.generate(
                model=chosen,
                prompt=prompt,
                size=size or DEFAULT_IMAGE_SIZE,
                n=1,
                **kwargs,
            )
        except Exception as e:
            logger.error(f"OpenAI image generation error: {describe_exception(e)}")
            raise map_provider_exception(e, provider="OpenAI") from e
        # Booked before the payload is read: an image that does not decode was
        # paid for too.
        usage = usage_from_response(
            getattr(response, "usage", None), model=reported_model(response)
        )
        await call.book(usage)
        item = (response.data or [None])[0]
        payload = getattr(item, "b64_json", None) if item else None
        if not payload:
            raise LLMProviderError(
                "OpenAI returned no image data (the model may return a URL "
                "instead of base64 — this provider expects base64)"
            )
        # Not a bare b64decode: a data-URL prefix would decode into a corrupt
        # image without raising, and the returned format is not always the
        # documented PNG. Both are read off the bytes.
        data, media_type = decode_image_payload(payload)
        return GeneratedImage(
            data=data,
            media_type=media_type,
            model=chosen,
            revised_prompt=getattr(item, "revised_prompt", None),
            usage=usage,
        )
