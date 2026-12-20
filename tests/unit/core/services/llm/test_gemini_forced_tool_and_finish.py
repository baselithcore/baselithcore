"""Gemini: a forced tool is forced, and an unusual finish is not silent.

* ``ToolChoice.forced("x")`` used to become function-calling mode ``ANY`` with
  no function name, which lets the model call any declared function. The name
  now travels as ``allowed_function_names``.
* A finish reason that is neither a normal stop, a refusal nor a truncation
  (``MALFORMED_FUNCTION_CALL``, ``MISSING_THOUGHT_SIGNATURE`` ...) used to
  surface as an empty answer with nothing in the logs. It now logs a warning;
  what the provider returns is unchanged.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from baselith.core.services.llm.providers import _gemini_response
from baselith.core.services.llm.providers._gemini_response import (
    warn_abnormal_finish,
)
from baselith.core.services.llm.providers.gemini_provider import GeminiProvider
from baselith.core.services.llm.tool_calling import (
    ANY,
    AUTO,
    NONE,
    LLMToolSpec,
    ToolChoice,
)

pytestmark = [pytest.mark.unit]

SPEC = LLMToolSpec(name="lookup", description="find", parameters={"type": "object"})
OTHER = LLMToolSpec(name="other", description="else", parameters={"type": "object"})

ABNORMAL = [
    "MALFORMED_FUNCTION_CALL",
    "UNEXPECTED_TOOL_CALL",
    "TOO_MANY_TOOL_CALLS",
    "MISSING_THOUGHT_SIGNATURE",
    "MALFORMED_RESPONSE",
    "OTHER",
]


def _response(finish="STOP", text="hello"):
    return SimpleNamespace(
        text=text,
        function_calls=[],
        candidates=[SimpleNamespace(finish_reason=finish, finish_message=None)],
        prompt_feedback=None,
        usage_metadata=SimpleNamespace(prompt_token_count=1, candidates_token_count=1),
    )


def _provider(*responses) -> GeminiProvider:
    provider = GeminiProvider(api_key="k")
    client = MagicMock()
    client.aio.models.generate_content = AsyncMock(return_value=responses[0])

    async def _open(**_kwargs):
        async def _chunks():
            for chunk in responses:
                yield chunk

        return _chunks()

    client.aio.models.generate_content_stream = AsyncMock(side_effect=_open)
    provider._client = client
    return provider


def _sent_config(provider: GeminiProvider) -> dict:
    return provider._client.aio.models.generate_content.await_args.kwargs["config"]


@pytest.fixture
def warnings_logged():
    """The ``extra`` of every abnormal-finish warning the provider logs."""
    with patch.object(_gemini_response.logger, "warning") as warn:
        yield lambda: [
            call.kwargs["extra"]
            for call in warn.call_args_list
            if call.args[0] == "llm_gemini_abnormal_finish"
        ]


class TestForcedTool:
    async def test_a_forced_tool_names_the_function(self) -> None:
        provider = _provider(_response())

        await provider.generate_structured(
            "hi", "m", tools=[SPEC, OTHER], tool_choice=ToolChoice.forced("lookup")
        )

        assert _sent_config(provider)["tool_config"] == {
            "function_calling_config": {
                "mode": "ANY",
                "allowed_function_names": ["lookup"],
            }
        }

    async def test_any_stays_unrestricted(self) -> None:
        provider = _provider(_response())

        await provider.generate_structured(
            "hi", "m", tools=[SPEC, OTHER], tool_choice=ANY
        )

        assert _sent_config(provider)["tool_config"] == {
            "function_calling_config": {"mode": "ANY"}
        }

    async def test_none_disables_calls(self) -> None:
        provider = _provider(_response())

        await provider.generate_structured("hi", "m", tools=[SPEC], tool_choice=NONE)

        assert _sent_config(provider)["tool_config"] == {
            "function_calling_config": {"mode": "NONE"}
        }

    @pytest.mark.parametrize("choice", [AUTO, None])
    async def test_auto_sends_no_tool_config(self, choice) -> None:
        provider = _provider(_response())

        await provider.generate_structured("hi", "m", tools=[SPEC], tool_choice=choice)

        assert "tool_config" not in _sent_config(provider)

    async def test_a_choice_without_tools_sends_nothing(self) -> None:
        provider = _provider(_response())

        await provider.generate_structured(
            "hi", "m", tool_choice=ToolChoice.forced("lookup")
        )

        assert "tool_config" not in _sent_config(provider)


class TestAbnormalFinish:
    @pytest.mark.parametrize("finish", ABNORMAL)
    async def test_generate_warns_and_returns_as_before(
        self, finish, warnings_logged
    ) -> None:
        provider = _provider(_response(finish=finish, text=""))

        text, _ = await provider.generate("hi", "gemini-3.8-flash")

        assert text == ""
        assert warnings_logged() == [
            {"model": "gemini-3.8-flash", "finish_reason": finish.lower()}
        ]

    @pytest.mark.parametrize("finish", ABNORMAL)
    async def test_structured_warns_and_keeps_the_stop_reason(
        self, finish, warnings_logged
    ) -> None:
        provider = _provider(_response(finish=finish, text=""))

        result = await provider.generate_structured("hi", "gemini-3.8-flash")

        assert result.stop_reason == finish.lower()
        assert warnings_logged() == [
            {"model": "gemini-3.8-flash", "finish_reason": finish.lower()}
        ]

    async def test_a_stream_warns_once_on_the_chunk_that_carries_it(
        self, warnings_logged
    ) -> None:
        provider = _provider(
            _response(text="a"),
            _response(text="", finish="MALFORMED_FUNCTION_CALL"),
        )

        pieces = [p async for p in provider.generate_stream("hi", "m")]

        assert [text for text, _ in pieces] == ["a"]
        assert warnings_logged() == [
            {"model": "m", "finish_reason": "malformed_function_call"}
        ]

    @pytest.mark.parametrize(
        "finish", ["STOP", "FINISH_REASON_UNSPECIFIED", None, "MAX_TOKENS", "SAFETY"]
    )
    async def test_a_normal_truncated_or_refused_finish_adds_no_warning(
        self, finish, warnings_logged
    ) -> None:
        provider = _provider(_response(finish=finish))

        await provider.generate("hi", "m", allow_refusal=True)
        await provider.generate_structured("hi", "m")

        assert warnings_logged() == []

    @pytest.mark.parametrize("stop", ["end_turn", "tool_use", "refusal", "max_tokens"])
    def test_the_neutral_stops_are_quiet(self, stop, warnings_logged) -> None:
        warn_abnormal_finish(stop, model="m")

        assert warnings_logged() == []
