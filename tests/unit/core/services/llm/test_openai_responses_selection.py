"""Which OpenAI wire API is used, and the guards around the carrier block.

``LLM_OPENAI_API=chat`` is the default and must stay exactly the provider that
existed before: same class, same Chat Completions calls, ``client.responses``
never touched. ``responses`` selects the subclass through the one factory
branch. The carrier ``ThinkingBlock`` the Responses provider stores must never
reach Anthropic after a fallback.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import SecretStr, ValidationError

from baselith.core.config.services import LLMConfig
from baselith.core.services.llm._message_mapping import (
    render_as_prompt,
    to_anthropic,
    to_openai,
)
from baselith.core.services.llm._message_types import (
    Message,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
)
from baselith.core.services.llm.provider_factory import create_provider
from baselith.core.services.llm.providers._openai_responses_input import (
    carrier_payload,
)
from baselith.core.services.llm.providers.openai_provider import OpenAIProvider
from baselith.core.services.llm.providers.openai_responses_provider import (
    OpenAIResponsesProvider,
)
from tests.unit.core.services.llm.anthropic_fakes import stream_of
from tests.unit.core.services.llm.openai_responses_support import (
    MODEL,
    load,
    make_provider,
)

pytestmark = pytest.mark.unit


def _config(**over):
    base = {
        "provider": "openai",
        "api_key": SecretStr("sk-test"),  # gitleaks:allow (fake fixture)
        "api_base": None,
        "request_timeout": 10.0,
        "connect_timeout": 2.0,
        "openai_reasoning_effort": "none",
    }
    base.update(over)
    return SimpleNamespace(**base)


class TestSetting:
    def test_the_default_is_chat(self):
        assert LLMConfig().openai_api == "chat"

    def test_the_variable_selects_responses(self, monkeypatch):
        monkeypatch.setenv("LLM_OPENAI_API", "responses")

        assert LLMConfig().openai_api == "responses"

    def test_case_and_surrounding_space_are_forgiven(self, monkeypatch):
        monkeypatch.setenv("LLM_OPENAI_API", "  Responses ")

        assert LLMConfig().openai_api == "responses"

    def test_a_blank_value_means_the_default(self, monkeypatch):
        monkeypatch.setenv("LLM_OPENAI_API", "")

        assert LLMConfig().openai_api == "chat"

    def test_an_unknown_value_is_refused_not_silently_ignored(self, monkeypatch):
        monkeypatch.setenv("LLM_OPENAI_API", "completions")

        with pytest.raises(ValidationError):
            LLMConfig()

    def test_the_python_name_works_in_code(self):
        assert LLMConfig(openai_api="responses").openai_api == "responses"


class TestFactory:
    @pytest.mark.parametrize(
        "config",
        [
            _config(),  # a config that has never heard of the setting
            _config(openai_api="chat"),
            MagicMock(  # a test double answers every attribute with a mock
                provider="openai", api_key=SecretStr("sk-test")
            ),
        ],
    )
    def test_chat_stays_the_plain_provider_class(self, config):
        provider = create_provider(config)

        assert type(provider) is OpenAIProvider

    def test_the_default_never_touches_the_responses_surface(self):
        client = MagicMock()
        client.chat.completions.create = AsyncMock(
            return_value=_chat_completion("hello")
        )
        provider = create_provider(_config(openai_api="chat"))
        provider.client = client  # type: ignore[attr-defined]

        import asyncio

        asyncio.run(provider.generate_messages([Message.user("hi")], "gpt-4o"))
        asyncio.run(provider.generate("hi", "gpt-4o"))

        client.chat.completions.create.assert_awaited()
        assert client.responses.mock_calls == []

    def test_chat_still_ignores_the_effort_hint(self):
        client = MagicMock()
        client.chat.completions.create = AsyncMock(
            return_value=_chat_completion("hello")
        )
        provider = create_provider(_config(openai_reasoning_effort=None))
        provider.client = client  # type: ignore[attr-defined]

        import asyncio

        asyncio.run(
            provider.generate_messages([Message.user("hi")], "gpt-5", effort="high")
        )

        sent = client.chat.completions.create.call_args.kwargs
        assert "reasoning" not in sent
        assert "reasoning_effort" not in sent

    def test_responses_builds_the_subclass_with_the_same_arguments(self):
        with patch(
            "baselith.core.services.llm.providers.openai_provider.openai"
        ) as sdk:
            sdk.AsyncOpenAI.return_value = MagicMock()
            provider = create_provider(
                _config(openai_api="responses", api_base="http://gw.local/v1")
            )
            provider._ensure_client()  # type: ignore[attr-defined]

        assert type(provider) is OpenAIResponsesProvider
        assert isinstance(provider, OpenAIProvider)
        kwargs = sdk.AsyncOpenAI.call_args.kwargs
        assert kwargs["base_url"] == "http://gw.local/v1"
        assert kwargs["max_retries"] == 0
        assert kwargs["api_key"] == "sk-test"  # gitleaks:allow (fake fixture)
        assert provider._reasoning_effort == "none"  # type: ignore[attr-defined]

    def test_a_missing_key_still_fails_before_any_class_is_chosen(self):
        from baselith.core.services.llm.exceptions import LLMProviderError

        with pytest.raises(LLMProviderError, match="API key"):
            create_provider(_config(openai_api="responses", api_key=None))

    def test_a_fallback_stage_on_openai_follows_the_setting(self):
        primary = LLMConfig(
            provider="anthropic", openai_api="responses", api_key="sk-test"
        )

        stage = create_provider(primary.model_copy(update={"provider": "openai"}))

        assert type(stage) is OpenAIResponsesProvider

    def test_the_real_config_round_trips_into_the_factory(self, monkeypatch):
        monkeypatch.setenv("LLM_PROVIDER", "openai")
        monkeypatch.setenv("LLM_API_KEY", "sk-test")
        monkeypatch.setenv("LLM_OPENAI_API", "responses")

        assert type(create_provider(LLMConfig())) is OpenAIResponsesProvider

    def test_importing_the_factory_does_not_import_the_responses_provider(self):
        import subprocess
        import sys
        from pathlib import Path

        # Run from the checkout under test: an isolated interpreter would
        # import whichever tree the environment installed instead.
        repo_root = Path(__file__).resolve().parents[5]
        code = (
            "import sys; import baselith.core.services.llm.provider_factory; "
            "bad = [m for m in sys.modules if 'openai_responses' in m]; "
            "print(bad); sys.exit(1 if bad else 0)"
        )
        done = subprocess.run(
            [sys.executable, "-c", code],
            check=False,
            cwd=repo_root,
            capture_output=True,
            text=True,
        )

        assert done.returncode == 0, done.stdout + done.stderr


def _chat_completion(text: str):
    message = MagicMock()
    message.content = text
    message.refusal = None
    message.tool_calls = []
    choice = MagicMock()
    choice.message = message
    choice.finish_reason = "stop"
    response = MagicMock()
    response.choices = [choice]
    response.usage.prompt_tokens = 3
    response.usage.completion_tokens = 2
    response.usage.total_tokens = 5
    response.usage.prompt_tokens_details = None
    return response


class TestNothingFallsThroughToChat:
    def test_every_generation_entry_point_is_overridden(self):
        """A method the subclass forgot would silently run on Chat Completions."""
        base = {
            name
            for name, member in vars(OpenAIProvider).items()
            if name.startswith("generate") and callable(member)
        }
        # Images are a different endpoint, shared deliberately.
        expected = base - {"generate_image"}

        assert expected <= set(vars(OpenAIResponsesProvider))

    def test_the_capabilities_are_declared(self):
        assert OpenAIResponsesProvider.supports_native_tools is True
        assert OpenAIResponsesProvider.supports_messages is True
        assert OpenAIResponsesProvider.supports_streaming_tools is False
        assert OpenAIProvider.supports_streaming_tools is True

    def test_the_error_label_is_still_openai(self):
        assert OpenAIResponsesProvider.provider_label == "OpenAI"

    @pytest.mark.asyncio
    async def test_close_releases_the_shared_client(self):
        provider, client = make_provider()

        await provider.close()

        client.close.assert_awaited_once()
        assert provider.client is None


def _carrier_turn() -> Message:
    return Message(
        role="assistant",
        content=[
            ThinkingBlock(
                payload=carrier_payload(
                    [{"type": "reasoning", "id": "rs_1", "encrypted_content": "ENC"}],
                    MODEL,
                )
            ),
            TextBlock("checking"),
            ToolUseBlock(id="call_1", name="lookup", input={"q": "x"}),
        ],
    )


class TestTheCarrierNeverReachesAnotherProvider:
    def test_anthropic_drops_it_and_keeps_the_ordinary_blocks(self):
        (turn,) = to_anthropic([_carrier_turn()])

        assert [b["type"] for b in turn["content"]] == ["text", "tool_use"]
        assert "ENC" not in repr(turn)

    def test_a_turn_holding_only_the_carrier_is_omitted_for_anthropic(self):
        only = Message(role="assistant", content=[_carrier_turn().content[0]])

        assert to_anthropic([only]) == []

    @pytest.mark.parametrize("kind", ["thinking", "redacted_thinking"])
    def test_anthropics_own_thinking_blocks_still_replay_verbatim(self, kind):
        payload = {"type": kind, "signature": "sig", "thinking": "hm", "data": "d"}

        (turn,) = to_anthropic(
            [Message(role="assistant", content=[ThinkingBlock(payload=payload)])]
        )

        assert turn["content"] == [payload]

    @pytest.mark.parametrize(
        "payload", [{}, {"signature": "s"}, {"type": "gemini_parts"}, {"type": None}]
    )
    def test_a_payload_that_is_not_an_anthropic_block_is_dropped(self, payload):
        turn = Message(
            role="assistant",
            content=[ThinkingBlock(payload=payload), TextBlock("answer")],
        )

        (wire,) = to_anthropic([turn])

        assert wire["content"] == [{"type": "text", "text": "answer"}]

    def test_chat_completions_and_the_transcript_ignore_it(self):
        assert to_openai([_carrier_turn()])[0]["content"] == "checking"
        assert "ENC" not in render_as_prompt([_carrier_turn()])

    @pytest.mark.asyncio
    async def test_a_real_responses_turn_survives_a_fallback_to_anthropic(self):
        from baselith.core.services.llm.providers.anthropic_provider import (
            AnthropicProvider,
        )

        provider, _ = make_provider(load("reasoning_function_call"))
        first = await provider.generate_messages([Message.user("w?")], MODEL)
        assert first.message is not None
        history = [Message.user("w?"), first.message]

        reply = MagicMock()
        reply.content = []
        reply.stop_reason = "end_turn"
        reply.stop_details = None
        reply.usage.input_tokens = 1
        reply.usage.output_tokens = 1
        reply.usage.cache_creation_input_tokens = 0
        reply.usage.cache_read_input_tokens = 0
        client = MagicMock()
        client.messages.create = AsyncMock(return_value=reply)
        client.messages.stream = stream_of(client.messages.create)
        with patch(
            "baselith.core.services.llm.providers.anthropic_provider.anthropic"
        ) as sdk:
            sdk.AsyncAnthropic.return_value = client
            sdk.NOT_GIVEN = "not_given"
            anthropic = AnthropicProvider(api_key="sk-ant-test")
            anthropic._ensure_client()
            await anthropic.generate_messages(history, "claude-opus-5")

        wire = client.messages.create.call_args.kwargs["messages"]
        assert "gAAAAB" not in repr(wire)
        assert "responses_output" not in repr(wire)
        assert [b["type"] for b in wire[1]["content"]] == ["tool_use"]


def test_the_chat_providers_own_signature_is_untouched():
    """The new provider is additive: the chat class keeps its public surface."""
    params = inspect.signature(OpenAIProvider.__init__).parameters

    assert list(params) == [
        "self",
        "api_key",
        "request_timeout",
        "connect_timeout",
        "base_url",
        "reasoning_effort",
    ]
