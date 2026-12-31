"""Gemini provider against the real google-genai types.

The rest of the Gemini tests use ``SimpleNamespace`` responses, which prove the
provider's own logic but not that the SDK accepts the request it builds nor
that its response objects carry the field names the provider reads. This module
closes that gap. ``google-genai`` is in the ``test`` dependency group, so it
runs in CI; it is skipped, loudly, only where the package is not installed.
"""

from __future__ import annotations

import pytest

pytest.importorskip(
    "google.genai",
    reason='needs the optional extra: pip install "baselith-core[gemini]"',
)

from google.genai import types

from baselith.core.services.llm.providers._gemini_client import (
    GEMINI_API_VERSION,
    gemini_http_options,
)
from baselith.core.services.llm.providers._gemini_response import (
    usage_from_gemini,
)
from baselith.core.services.llm.providers.gemini_provider import (
    GeminiProvider,
    _response_stop,
)
from baselith.core.services.llm.tool_calling import (
    LLMToolSpec,
    ResponseFormat,
    ToolChoice,
)
from baselith.core.services.llm.usage import Usage

pytestmark = [pytest.mark.unit]

SPEC = LLMToolSpec(
    name="lookup",
    description="find things",
    parameters={"type": "object", "properties": {"q": {"type": "string"}}},
)


def _response(
    finish: str = "STOP", *, calls: bool = False
) -> types.GenerateContentResponse:
    """A ``generateContent`` reply as the REST API serialises it."""
    part: dict[str, object] = (
        {"functionCall": {"name": "lookup", "args": {"q": "x"}}}
        if calls
        else {"text": "hello"}
    )
    return types.GenerateContentResponse.model_validate(
        {
            "candidates": [
                {
                    "content": {"role": "model", "parts": [part]},
                    "finishReason": finish,
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 1000,
                "cachedContentTokenCount": 400,
                "candidatesTokenCount": 200,
                "thoughtsTokenCount": 300,
                "toolUsePromptTokenCount": 50,
                "totalTokenCount": 1550,
            },
        }
    )


class TestRequestShape:
    def test_a_forced_tool_config_is_accepted_by_the_sdk(self) -> None:
        config = GeminiProvider(api_key="k")._config(
            tools=[SPEC], tool_choice=ToolChoice.forced("lookup")
        )

        parsed = types.GenerateContentConfig.model_validate(config)

        assert parsed.tool_config is not None
        calling = parsed.tool_config.function_calling_config
        assert calling is not None
        assert calling.mode == types.FunctionCallingConfigMode.ANY
        assert calling.allowed_function_names == ["lookup"]

    def test_the_whole_config_validates(self) -> None:
        config = GeminiProvider(api_key="k")._config(
            system="be terse",
            temperature=0.2,
            max_tokens=99,
            tools=[SPEC],
            tool_choice=ToolChoice(mode="any"),
            response_format=ResponseFormat(schema={"type": "object"}, name="Out"),
        )

        parsed = types.GenerateContentConfig.model_validate(config)

        assert parsed.max_output_tokens == 99
        assert parsed.tools is not None


class TestResponseShape:
    def test_usage_is_read_from_the_sdk_metadata_fields(self) -> None:
        usage = usage_from_gemini(_response())

        assert usage == Usage(
            input_tokens=650, output_tokens=500, cache_read_tokens=400
        )
        assert usage.total == 1550

    def test_a_metadata_less_response_has_no_usage(self) -> None:
        empty = types.GenerateContentResponse.model_validate({})

        assert usage_from_gemini(empty).is_empty

    @pytest.mark.parametrize(
        ("finish", "stop"),
        [
            ("STOP", "end_turn"),
            ("MAX_TOKENS", "max_tokens"),
            ("SAFETY", "refusal"),
            ("MALFORMED_FUNCTION_CALL", "malformed_function_call"),
            ("MISSING_THOUGHT_SIGNATURE", "missing_thought_signature"),
        ],
    )
    def test_the_finish_enum_maps_to_the_neutral_stop(self, finish, stop) -> None:
        assert _response_stop(_response(finish))[0] == stop

    def test_function_calls_are_extracted(self) -> None:
        calls = GeminiProvider._extract_tool_calls(_response(calls=True))

        assert [(c.name, c.arguments) for c in calls] == [("lookup", {"q": "x"})]


class TestClientOptions:
    """The options the provider hands the client are the ones the SDK ends up using."""

    def test_the_sdk_uses_the_pinned_api_version_and_deadline(self) -> None:
        from google import genai

        client = genai.Client(
            api_key="test-key", http_options=gemini_http_options(12.5)
        )

        options = client._api_client._http_options
        assert options.api_version == GEMINI_API_VERSION == "v1beta"
        assert options.timeout == 12500

    def test_the_pin_is_what_keeps_the_api_version_stable(self) -> None:
        # google-genai 3.0 changed the default API version from v1beta to v1.
        # Without the pin the answer to "which API do my requests go to" would
        # depend on which SDK release the deployment resolved; this test fails
        # if the options ever stop naming one.
        assert gemini_http_options(30)["api_version"] == GEMINI_API_VERSION
