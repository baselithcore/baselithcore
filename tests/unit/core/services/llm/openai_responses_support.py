"""Shared helpers for the OpenAI Responses provider tests.

Every response is built with the installed SDK's own
``openai.types.responses.Response.model_validate`` from a JSON fixture under
``fixtures/openai_responses/``. A fixture that the SDK would reject, or a field
the provider reads that the SDK model does not have, fails loudly here instead
of passing against a hand-rolled mock; and because ``openai`` is a hard
dependency none of this needs a key or a network.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
from openai.types.responses import Response

from baselith.core.services.llm.providers.openai_responses_provider import (
    OpenAIResponsesProvider,
)

FIXTURES = Path(__file__).parent / "fixtures" / "openai_responses"
MODEL = "gpt-5"


def raw(name: str) -> dict[str, Any]:
    """A fixture's JSON, as a fresh dict."""
    loaded: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text())
    return loaded


def load(name: str) -> Response:
    """A fixture, validated through the SDK's own response model."""
    return Response.model_validate(raw(name))


def make_client(*replies: Any) -> MagicMock:
    """A fake ``AsyncOpenAI`` whose ``responses.create`` answers in order.

    Each reply is a ``Response`` (returned) or an exception (raised). The chat
    surface is a plain mock so a test can assert it was never touched.
    """
    client = MagicMock()
    client.responses.create = AsyncMock(side_effect=list(replies))
    client.chat = MagicMock()
    client.close = AsyncMock()
    return client


def make_provider(
    *replies: Any, reasoning_effort: str | None = None
) -> tuple[OpenAIResponsesProvider, MagicMock]:
    """A Responses provider wired to a fake client."""
    provider = OpenAIResponsesProvider(
        api_key="sk-test",  # gitleaks:allow (fake fixture)
        reasoning_effort=reasoning_effort,
    )
    client = make_client(*replies)
    provider.client = client
    return provider, client


def sent(client: MagicMock, call: int = 0) -> dict[str, Any]:
    """The keyword arguments of the *call*-th ``responses.create``."""
    kwargs: dict[str, Any] = client.responses.create.call_args_list[call].kwargs
    return kwargs


def sdk_error(cls: type[Exception], status: int, message: str = "boom") -> Exception:
    """An SDK ``APIStatusError`` subclass with a real ``httpx`` response."""
    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    response = httpx.Response(status, request=request)
    return cls(message, response=response, body=None)  # type: ignore[call-arg]
