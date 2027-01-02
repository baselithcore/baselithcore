"""A streamed request refused as too long keeps the type the caller acts on."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from baselith.core.config.services import LLMConfig
from baselith.core.services.llm.errors import LLMClientError, LLMContextOverflowError
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.service import LLMService

pytestmark = pytest.mark.unit


def _service(error: Exception) -> LLMService:
    async def _stream(**_: Any) -> AsyncIterator[tuple[str, int]]:
        raise error
        yield  # pragma: no cover - makes this a generator

    config = LLMConfig(provider="ollama", model="llama3.2", fallback_chain="openai:m")
    with patch.object(LLMService, "_create_provider", return_value=AsyncMock()):
        service = LLMService(config=config, enable_cache=False)
    service.provider.generate_stream = _stream
    return service


async def _drain(service: LLMService) -> None:
    async for _ in service.generate_response_stream("p"):
        pass


async def test_an_overflow_reaches_the_caller_as_one() -> None:
    with pytest.raises(LLMContextOverflowError):
        await _drain(_service(LLMContextOverflowError("too long", status_code=400)))


async def test_another_bad_request_is_still_a_failed_stream() -> None:
    with pytest.raises(LLMProviderError, match="Streaming failed") as caught:
        await _drain(_service(LLMClientError("bad schema", status_code=400)))
    assert not isinstance(caught.value, LLMContextOverflowError)
