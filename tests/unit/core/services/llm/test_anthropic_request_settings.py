"""Beta flags and extra headers reach the Anthropic provider from settings.

``AnthropicProvider`` always accepted ``betas`` / ``extra_headers`` (and routes
through ``client.beta.messages`` when betas are set), but nothing supplied
them: the provider factory built it with neither. ``LLM_ANTHROPIC_BETAS`` and
``LLM_ANTHROPIC_EXTRA_HEADERS`` now do, and both default to empty, which is
today's behaviour: the stable endpoint, no beta header, no extra header.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from pydantic import SecretStr

from baselith.core.config.services import LLMConfig
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.provider_factory import create_provider
from tests.unit.core.services.llm.anthropic_fakes import stream_of

pytestmark = pytest.mark.unit

_SDK = "baselith.core.services.llm.providers.anthropic_provider.anthropic"
GATEWAY_TOKEN = "gw-tok-9f3a1c"  # gitleaks:allow (fake fixture)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("LLM_ANTHROPIC_BETAS", "LLM_ANTHROPIC_EXTRA_HEADERS"):
        monkeypatch.delenv(name, raising=False)


def _config(**fields) -> LLMConfig:
    base = {"provider": "anthropic", "model": "claude-opus-5", "api_key": "sk-ant-x"}
    return LLMConfig(**{**base, **fields})


def _provider(config):
    with patch(_SDK) as sdk:
        sdk.AsyncAnthropic.return_value = MagicMock()
        return create_provider(config)


class TestSettings:
    def test_defaults_are_empty(self):
        config = _config()

        assert config.anthropic_betas == []
        assert config.anthropic_extra_headers is None

    def test_betas_read_a_comma_separated_env_value(self, monkeypatch):
        monkeypatch.setenv("LLM_ANTHROPIC_BETAS", "files-api-2025-04-14, other-beta")

        assert _config().anthropic_betas == ["files-api-2025-04-14", "other-beta"]

    def test_betas_read_a_json_array_env_value(self, monkeypatch):
        monkeypatch.setenv("LLM_ANTHROPIC_BETAS", '["a-beta", "b-beta"]')

        assert _config().anthropic_betas == ["a-beta", "b-beta"]

    def test_a_blank_value_means_none(self, monkeypatch):
        monkeypatch.setenv("LLM_ANTHROPIC_BETAS", "  ")
        monkeypatch.setenv("LLM_ANTHROPIC_EXTRA_HEADERS", "")

        config = _config()

        assert config.anthropic_betas == []
        assert config.anthropic_extra_headers is None

    def test_both_can_be_set_by_python_name(self):
        config = _config(anthropic_betas=["x-beta"], anthropic_extra_headers="{}")

        assert config.anthropic_betas == ["x-beta"]
        assert isinstance(config.anthropic_extra_headers, SecretStr)

    def test_header_values_stay_out_of_the_config_repr(self, monkeypatch):
        monkeypatch.setenv(
            "LLM_ANTHROPIC_EXTRA_HEADERS", json.dumps({"Authorization": GATEWAY_TOKEN})
        )
        config = _config()

        assert GATEWAY_TOKEN not in repr(config)
        assert GATEWAY_TOKEN not in str(config)
        assert GATEWAY_TOKEN not in repr(config.anthropic_extra_headers)


class TestFactory:
    def test_nothing_configured_changes_nothing(self):
        provider = _provider(_config())

        assert provider._betas == []
        assert provider._extra_headers == {}
        client = MagicMock()
        provider.client = client
        api, extra = provider._messages_api({})
        assert api is client.messages
        assert extra == {}

    def test_betas_reach_the_provider_and_select_the_beta_endpoint(self):
        provider = _provider(_config(anthropic_betas=["files-api-2025-04-14"]))
        client = MagicMock()
        provider.client = client

        api, extra = provider._messages_api({})

        assert api is client.beta.messages
        assert extra["betas"] == ["files-api-2025-04-14"]

    def test_headers_reach_the_provider_as_secrets(self):
        provider = _provider(
            _config(
                anthropic_extra_headers=json.dumps(
                    {"Authorization": GATEWAY_TOKEN, "X-Route": "team-a"}
                )
            )
        )

        assert all(isinstance(v, SecretStr) for v in provider._extra_headers.values())
        assert GATEWAY_TOKEN not in repr(provider._extra_headers)
        assert GATEWAY_TOKEN not in repr(vars(provider))

    @pytest.mark.asyncio
    async def test_headers_are_sent_on_the_wire_and_per_call_ones_win(self):
        provider = _provider(
            _config(
                anthropic_extra_headers=json.dumps(
                    {"Authorization": GATEWAY_TOKEN, "X-Route": "team-a"}
                )
            )
        )
        response = MagicMock()
        block = MagicMock()
        block.type = "text"
        block.text = "ok"
        response.content = [block]
        response.stop_reason = "end_turn"
        response.stop_details = None
        response.usage.input_tokens = 1
        response.usage.output_tokens = 1
        response.usage.cache_creation_input_tokens = 0
        response.usage.cache_read_input_tokens = 0
        client = MagicMock()
        client.messages.create = AsyncMock(return_value=response)
        client.messages.stream = stream_of(client.messages.create)
        provider.client = client

        await provider.generate(
            "hi", "claude-opus-5", extra_headers={"X-Route": "call"}
        )

        sent = client.messages.create.call_args.kwargs["extra_headers"]
        assert sent == {"Authorization": GATEWAY_TOKEN, "X-Route": "call"}

    def test_a_malformed_header_value_fails_without_echoing_it(self):
        secret = f"not-json-{GATEWAY_TOKEN}"
        with pytest.raises(LLMProviderError) as excinfo:
            _provider(_config(anthropic_extra_headers=secret))

        assert "LLM_ANTHROPIC_EXTRA_HEADERS" in str(excinfo.value)
        assert GATEWAY_TOKEN not in str(excinfo.value)
        assert GATEWAY_TOKEN not in repr(excinfo.value)

    @pytest.mark.parametrize(
        "bad",
        [
            json.dumps(["a", "b"]),
            json.dumps({"X-Route": 3}),
            json.dumps({"": "empty-name"}),
            json.dumps("a string"),
        ],
    )
    def test_anything_but_an_object_of_strings_is_refused(self, bad):
        with pytest.raises(LLMProviderError, match="JSON object"):
            _provider(_config(anthropic_extra_headers=bad))

    def test_other_providers_never_see_them(self):
        config = _config(
            provider="openai",
            anthropic_betas=["files-api-2025-04-14"],
            anthropic_extra_headers=json.dumps({"X": "y"}),
        )

        with patch(
            "baselith.core.services.llm.providers.openai_provider.openai"
        ) as sdk:
            sdk.AsyncOpenAI.return_value = MagicMock()
            provider = create_provider(config)

        assert type(provider).__name__ == "OpenAIProvider"

    def test_a_test_double_config_is_ignored_not_trusted(self):
        """A Mock/SimpleNamespace config answers every attribute truthily."""
        double = Mock(
            provider="anthropic",
            api_key=SecretStr("sk-ant-x"),
            anthropic_backend="api",
        )
        provider = _provider(double)

        assert provider._betas == []
        assert provider._extra_headers == {}

        bare = SimpleNamespace(provider="anthropic", api_key=SecretStr("sk-ant-x"))
        provider = _provider(bare)

        assert provider._betas == []
        assert provider._extra_headers == {}

    def test_a_fallback_clone_keeps_the_settings(self):
        config = _config(anthropic_betas=["files-api-2025-04-14"])

        clone = config.model_copy(update={"model": "claude-sonnet-5"})

        assert clone.anthropic_betas == ["files-api-2025-04-14"]
