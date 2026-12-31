"""VisionService keeps its provider credentials wrapped in ``SecretStr``.

The keys used to sit on the service as plain ``str``: any ``repr(vars(service))``,
debugger frame or Sentry local carried them in clear. They are now stored wrapped
(accepting either a ``str`` or a ``SecretStr`` from every source) and unwrapped
only where the request is built.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import SecretStr

from baselith.core.services.vision import backends, media_backends
from baselith.core.services.vision.models import (
    ImageContent,
    VisionProvider,
    VisionRequest,
)
from baselith.core.services.vision.service import (
    VisionService,
    register_api_key_resolver,
    unregister_api_key_resolver,
)

pytestmark = pytest.mark.unit

OPENAI = "sk-openai-0123456789"
ANTHROPIC = "sk-ant-0123456789"
GOOGLE = "AIza-0123456789"


def _config(**keys):
    config = MagicMock()
    config.provider = "openai"
    config.openai_api_key = keys.get("openai")
    config.anthropic_api_key = keys.get("anthropic")
    config.google_api_key = keys.get("google")
    config.ollama_url = "http://localhost:11434"
    for name in ("openai_model", "anthropic_model", "google_model", "ollama_model"):
        setattr(config, name, None)
    config.openai_audio_model = None
    return config


def _service(config=None, **kwargs) -> VisionService:
    with patch(
        "baselith.core.services.vision.service.get_vision_config",
        return_value=config or _config(),
    ):
        return VisionService(**kwargs)


class TestStoredWrapped:
    def test_str_arguments_are_wrapped(self):
        service = _service(
            openai_api_key=OPENAI, anthropic_api_key=ANTHROPIC, google_api_key=GOOGLE
        )

        assert isinstance(service._openai_key, SecretStr)
        assert isinstance(service._anthropic_key, SecretStr)
        assert isinstance(service._google_key, SecretStr)
        assert service._openai_key.get_secret_value() == OPENAI

    def test_secretstr_arguments_are_kept(self):
        key = SecretStr(ANTHROPIC)

        service = _service(anthropic_api_key=key)

        assert service._anthropic_key is key

    def test_config_keys_stay_wrapped(self):
        service = _service(
            _config(
                openai=SecretStr(OPENAI),
                anthropic=SecretStr(ANTHROPIC),
                google=SecretStr(GOOGLE),
            )
        )

        assert service._openai_key.get_secret_value() == OPENAI
        assert service._anthropic_key.get_secret_value() == ANTHROPIC
        assert service._google_key.get_secret_value() == GOOGLE

    def test_a_resolver_key_is_wrapped(self):
        def resolver(provider: str) -> str | None:
            return {"google": GOOGLE}.get(provider)

        register_api_key_resolver(resolver)
        try:
            service = _service()
        finally:
            unregister_api_key_resolver(resolver)

        assert isinstance(service._google_key, SecretStr)
        assert service._google_key.get_secret_value() == GOOGLE

    def test_precedence_is_unchanged(self):
        """Explicit argument, then resolver, then config."""

        def resolver(provider: str) -> str | None:
            return "from-resolver" if provider == "openai" else None

        register_api_key_resolver(resolver)
        try:
            config = _config(openai=SecretStr("from-config"))
            from_resolver = _service(config)
            explicit = _service(config, openai_api_key="explicit")
        finally:
            unregister_api_key_resolver(resolver)
        from_config = _service(config)

        assert from_resolver._openai_key.get_secret_value() == "from-resolver"
        assert explicit._openai_key.get_secret_value() == "explicit"
        assert from_config._openai_key.get_secret_value() == "from-config"

    def test_a_blank_key_is_not_a_key(self):
        service = _service(openai_api_key="", anthropic_api_key=SecretStr(""))

        assert service._openai_key is None
        assert service._anthropic_key is None

    def test_availability_reflects_the_keys(self):
        service = _service(openai_api_key=OPENAI)

        assert bool(service._openai_key) is True
        assert not service._anthropic_key
        assert not service._google_key


class TestNeverInClear:
    def test_repr_and_vars_do_not_show_the_keys(self):
        service = _service(
            openai_api_key=OPENAI, anthropic_api_key=ANTHROPIC, google_api_key=GOOGLE
        )

        blob = repr(vars(service)) + repr(service) + str(service.__dict__)

        for key in (OPENAI, ANTHROPIC, GOOGLE):
            assert key not in blob

    def test_the_initialisation_log_carries_no_key(self):
        with patch("baselith.core.services.vision.service.logger") as log:
            _service(openai_api_key=OPENAI, google_api_key=GOOGLE)

        logged = repr(log.info.call_args)
        assert OPENAI not in logged
        assert GOOGLE not in logged


@pytest.mark.asyncio
class TestRevealedOnlyAtTheRequest:
    async def test_anthropic_image_request_sends_the_raw_key(self):
        service = _service(anthropic_api_key=ANTHROPIC)
        client = AsyncMock()
        response = MagicMock()
        response.json.return_value = {
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        client.post.return_value = response
        service._http_client = client
        request = VisionRequest(
            prompt="p",
            images=[ImageContent.from_url("http://example.com/a.png")],
            provider=VisionProvider.ANTHROPIC,
        )

        await service.analyze(request)

        headers = client.post.await_args.kwargs["headers"]
        assert headers["x-api-key"] == ANTHROPIC
        assert isinstance(headers["x-api-key"], str)

    async def test_gemini_keeps_the_header_and_never_the_url(self):
        service = _service(google_api_key=SecretStr(GOOGLE))
        client = AsyncMock()
        response = MagicMock()
        response.json.return_value = {
            "candidates": [
                {"finishReason": "STOP", "content": {"parts": [{"text": "ok"}]}}
            ]
        }
        client.post.return_value = response
        service._http_client = client

        await backends.analyze_google(
            service, VisionRequest(prompt="p", provider=VisionProvider.GOOGLE), "p"
        )

        call = client.post.await_args
        assert call.kwargs["headers"]["x-goog-api-key"] == GOOGLE
        assert "params" not in call.kwargs
        assert GOOGLE not in call.args[0]

    async def test_gemini_media_path_sends_the_raw_header_too(self):
        service = _service(google_api_key=GOOGLE)
        client = AsyncMock()
        response = MagicMock()
        response.json.return_value = {
            "candidates": [
                {"finishReason": "STOP", "content": {"parts": [{"text": "ok"}]}}
            ]
        }
        client.post.return_value = response
        service._http_client = client

        await media_backends._google_generate(service, [{"text": "p"}])

        assert client.post.await_args.kwargs["headers"]["x-goog-api-key"] == GOOGLE

    async def test_the_openai_client_is_built_with_the_raw_key(self):
        service = _service(openai_api_key=SecretStr(OPENAI))

        with patch("openai.AsyncOpenAI") as sdk:
            service._get_openai_client()

        assert sdk.call_args.kwargs["api_key"] == OPENAI
        assert isinstance(sdk.call_args.kwargs["api_key"], str)

    async def test_the_document_path_sends_the_raw_anthropic_key(self):
        service = _service(anthropic_api_key=ANTHROPIC)
        client = AsyncMock()
        response = MagicMock()
        response.json.return_value = {
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "usage": {},
        }
        client.post.return_value = response
        service._http_client = client
        document = MagicMock()
        document.to_anthropic_format.return_value = {"type": "document"}

        await media_backends.analyze_document_anthropic(service, document, "p")

        assert client.post.await_args.kwargs["headers"]["x-api-key"] == ANTHROPIC

    @pytest.mark.parametrize(
        ("call", "message"),
        [
            (backends.analyze_openai, "OpenAI API key not configured"),
            (backends.analyze_anthropic, "Anthropic API key not configured"),
            (backends.analyze_google, "Google API key not configured"),
        ],
    )
    async def test_a_missing_key_still_fails_clearly(self, call, message):
        service = _service()

        with pytest.raises(ValueError, match=message):
            await call(service, VisionRequest(prompt="p"), "p")

    async def test_a_plain_str_assigned_by_older_code_still_works(self):
        """Code that sets the private attribute to a ``str`` keeps working."""
        service = _service()
        service._google_key = GOOGLE
        client = AsyncMock()
        response = MagicMock()
        response.json.return_value = {
            "candidates": [
                {"finishReason": "STOP", "content": {"parts": [{"text": "ok"}]}}
            ]
        }
        client.post.return_value = response
        service._http_client = client

        await media_backends._google_generate(service, [{"text": "p"}])

        assert client.post.await_args.kwargs["headers"]["x-goog-api-key"] == GOOGLE
