"""No entry point of the LLM service puts a provider's text in what it raises.

The exception travels further than its own caller: workflow steps, plugin
handlers and job records quote ``str(exc)``. So the text is dropped where it is
first wrapped, and only the log keeps it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from baselith.core.config.services import LLMConfig
from baselith.core.services.llm.errors import map_provider_exception
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.messages import Message
from baselith.core.services.llm.service import LLMService

#: Synthetic, and in no known credential format.
KEY = "acme_live_7f3c9d0e5b2a4861"  # gitleaks:allow (fake fixture)


class _ProviderStatusError(Exception):
    status_code = 400


def _service(fallback_chain: str = "") -> LLMService:
    async def dies(**_: Any) -> AsyncIterator[tuple[str, int]]:
        raise _ProviderStatusError(f"bad key {KEY}")
        yield  # pragma: no cover - makes this a generator

    provider = AsyncMock()
    for call in ("generate", "generate_structured", "generate_messages"):
        getattr(provider, call).side_effect = _ProviderStatusError(f"bad key {KEY}")
    provider.generate_stream = dies
    config = LLMConfig(
        provider="ollama", model="llama3.2", fallback_chain=fallback_chain
    )
    with patch.object(LLMService, "_create_provider", return_value=provider):
        return LLMService(config=config, enable_cache=False)


async def _stream(service: LLMService) -> None:
    async for _ in service.generate_response_stream("p"):
        pass


CALLS: list[Any] = [
    pytest.param(lambda s: s.generate_response("p"), id="text"),
    pytest.param(_stream, id="stream"),
    pytest.param(lambda s: s.generate("p"), id="structured"),
    pytest.param(lambda s: s.generate_messages([Message.user("p")]), id="messages"),
]


@pytest.mark.parametrize("chain", ["", "ollama:other"])
@pytest.mark.parametrize("call", CALLS)
async def test_a_failed_call_names_the_error_and_not_its_text(
    call: Callable[[LLMService], Awaitable[Any]], chain: str
) -> None:
    service = _service(chain)
    with (
        patch(
            "baselith.core.services.llm._stream_fallback._clone_service",
            return_value=_service(),
        ),
        pytest.raises(LLMProviderError) as caught,
    ):
        await call(service)

    assert "_ProviderStatusError" in str(caught.value)
    assert KEY not in str(caught.value)
    assert KEY not in repr(caught.value)


@pytest.mark.parametrize("redact", [True, False])
def test_the_redact_switch_is_accepted_and_changes_nothing(redact: bool) -> None:
    """A provider written against it keeps working; it can no longer opt out."""
    with pytest.warns(DeprecationWarning, match="redact="):
        mapped = map_provider_exception(
            RuntimeError("prompt was: my salary"), provider="Acme", redact=redact
        )
    assert str(mapped) == "Acme error: RuntimeError"
