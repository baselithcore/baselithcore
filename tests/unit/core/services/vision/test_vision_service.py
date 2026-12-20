"""Tests for Vision Service."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import SecretStr

from baselith.core.services.vision.models import (
    ImageContent,
    VisionCapability,
    VisionProvider,
    VisionRequest,
)
from baselith.core.services.vision.service import VisionService


@pytest.fixture
def vision_service():
    # VisionConfig fields are typed `Optional[SecretStr]`, and the service
    # reads them via `.get_secret_value()`. Mock with real SecretStr so the
    # accessor works without patching the method shape.
    with patch(
        "baselith.core.services.vision.service.get_vision_config"
    ) as mock_config:
        mock_config.return_value.provider = "openai"
        mock_config.return_value.openai_api_key = SecretStr("fake-key")
        mock_config.return_value.anthropic_api_key = SecretStr("fake-key")
        mock_config.return_value.google_api_key = SecretStr("fake-google-key")
        mock_config.return_value.ollama_url = "http://localhost:11434"
        mock_config.return_value.openai_model = None
        mock_config.return_value.anthropic_model = None
        mock_config.return_value.google_model = None
        mock_config.return_value.ollama_model = None

        service = VisionService(openai_api_key="fake-key", anthropic_api_key="fake-key")
        yield service


@pytest.mark.asyncio
async def test_models_default_when_config_unset(vision_service):
    # When per-provider model config is unset, the service falls back to the
    # class defaults (no regression for existing deployments).
    assert (
        vision_service.models[VisionProvider.OPENAI]
        == VisionService.DEFAULT_MODELS[VisionProvider.OPENAI]
    )


@pytest.mark.asyncio
async def test_models_resolved_from_config():
    # Config-supplied model identifiers override the class defaults.
    with patch(
        "baselith.core.services.vision.service.get_vision_config"
    ) as mock_config:
        mock_config.return_value.provider = "openai"
        mock_config.return_value.openai_api_key = SecretStr("fake-key")
        mock_config.return_value.anthropic_api_key = None
        mock_config.return_value.google_api_key = None
        mock_config.return_value.ollama_url = "http://localhost:11434"
        mock_config.return_value.openai_model = "gpt-4o-mini"
        mock_config.return_value.anthropic_model = "claude-custom"
        mock_config.return_value.google_model = "gemini-custom"
        mock_config.return_value.ollama_model = "llava:13b"

        service = VisionService(openai_api_key="fake-key")
        assert service.models[VisionProvider.OPENAI] == "gpt-4o-mini"
        assert service.models[VisionProvider.ANTHROPIC] == "claude-custom"
        assert service.models[VisionProvider.GOOGLE] == "gemini-custom"
        assert service.models[VisionProvider.OLLAMA] == "llava:13b"


@pytest.mark.asyncio
async def test_init(vision_service):
    assert vision_service.default_provider == VisionProvider.OPENAI
    # Held wrapped: see test_vision_secret_keys.py.
    assert vision_service._openai_key.get_secret_value() == "fake-key"
    assert vision_service._anthropic_key.get_secret_value() == "fake-key"


@pytest.mark.asyncio
async def test_analyze_openai(vision_service):
    with patch("openai.AsyncOpenAI") as mock_cls:
        mock_client = AsyncMock()
        mock_cls.return_value = mock_client
        mock_response = MagicMock()
        # Mock successful response
        mock_response.choices = [MagicMock(message=MagicMock(content="A cat"))]
        mock_response.usage.total_tokens = 100
        mock_client.chat.completions.create.return_value = mock_response

        request = VisionRequest(
            prompt="What is this?",
            images=[ImageContent.from_url("http://example.com/cat.jpg")],
            provider=VisionProvider.OPENAI,
        )
        response = await vision_service.analyze(request)

        assert response.success
        assert response.content == "A cat"
        assert response.provider == "openai"
        mock_client.chat.completions.create.assert_awaited_once()
        # Chat Completions rejects the legacy name on current models (HTTP 400
        # "Use 'max_completion_tokens' instead"), which broke the browser agent.
        sent = mock_client.chat.completions.create.call_args.kwargs
        assert "max_tokens" not in sent
        assert sent["max_completion_tokens"] == request.max_tokens


@pytest.mark.asyncio
async def test_analyze_openai_reasoning_model_drops_custom_temperature(vision_service):
    vision_service.models[VisionProvider.OPENAI] = "gpt-5-vision"
    with patch("openai.AsyncOpenAI") as mock_cls:
        mock_client = AsyncMock()
        mock_cls.return_value = mock_client
        mock_response = MagicMock()
        mock_response.choices = [MagicMock(message=MagicMock(content="{}"))]
        mock_response.usage.total_tokens = 10
        mock_client.chat.completions.create.return_value = mock_response

        request = VisionRequest(
            prompt="What is this?",
            images=[ImageContent.from_url("http://example.com/cat.jpg")],
            provider=VisionProvider.OPENAI,
            temperature=0.2,
        )
        await vision_service.analyze(request)

        sent = mock_client.chat.completions.create.call_args.kwargs
        assert "temperature" not in sent  # reasoning models take only the default
        assert "max_tokens" not in sent


@pytest.mark.asyncio
async def test_analyze_anthropic(vision_service):
    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client_cls.return_value = mock_client

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "content": [{"type": "text", "text": "A dog"}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
        mock_response.raise_for_status = MagicMock()
        mock_client.post.return_value = mock_response

        request = VisionRequest(
            prompt="Describe",
            images=[ImageContent.from_base64("base64_data")],
            provider=VisionProvider.ANTHROPIC,
        )
        response = await vision_service.analyze(request)

        assert response.success
        assert response.content == "A dog"
        assert response.provider == "anthropic"
        mock_client.post.assert_awaited_once()
        assert (
            mock_client.post.call_args[0][0] == "https://api.anthropic.com/v1/messages"
        )


@pytest.mark.asyncio
async def test_analyze_google(vision_service):
    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client_cls.return_value = mock_client

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "A bird"}]}}],
            "usageMetadata": {"totalTokenCount": 20},
        }
        mock_response.raise_for_status = MagicMock()
        mock_client.post.return_value = mock_response

        request = VisionRequest(
            prompt="Describe",
            images=[ImageContent.from_base64("fake_data", media_type="image/jpeg")],
            provider=VisionProvider.GOOGLE,
        )
        response = await vision_service.analyze(request)

        assert response.success
        assert response.content == "A bird"
        assert response.provider == "google"
        mock_client.post.assert_awaited_once()
        url = mock_client.post.call_args[0][0]
        assert url.startswith("https://generativelanguage.googleapis.com/v1/models/")


@pytest.mark.asyncio
async def test_analyze_ollama(vision_service):
    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client_cls.return_value = mock_client

        mock_response = MagicMock()
        mock_response.json.return_value = {"response": "A llama", "eval_count": 50}
        mock_response.raise_for_status = MagicMock()
        mock_client.post.return_value = mock_response

        request = VisionRequest(
            prompt="Describe",
            images=[ImageContent.from_base64("fake_data")],
            provider=VisionProvider.OLLAMA,
        )
        response = await vision_service.analyze(request)

        assert response.success
        assert response.content == "A llama"
        assert response.provider == "ollama"
        mock_client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_convenience_methods(vision_service):
    mock_resp = MagicMock()
    mock_resp.content = "Analysis result"
    mock_resp.tokens_used = 10

    with patch.object(
        vision_service, "analyze", new_callable=AsyncMock
    ) as mock_analyze:
        mock_analyze.return_value = mock_resp
        image = ImageContent.from_base64("test")

        # Test describe_image
        res = await vision_service.describe_image(image)
        assert res == "Analysis result"
        assert (
            mock_analyze.call_args[0][0].capability == VisionCapability.IMAGE_ANALYSIS
        )

        # Test extract_text
        res = await vision_service.extract_text(image)
        assert res == "Analysis result"
        assert mock_analyze.call_args[0][0].capability == VisionCapability.OCR

        # Test analyze_screenshot
        res = await vision_service.analyze_screenshot(image, "Where is the button?")
        assert res == "Analysis result"
        req = mock_analyze.call_args[0][0]
        assert req.capability == VisionCapability.SCREENSHOT_ANALYSIS
        assert req.prompt == "Where is the button?"

        # Test analyze_diagram
        res = await vision_service.analyze_diagram(image)
        assert res == "Analysis result"
        assert (
            mock_analyze.call_args[0][0].capability
            == VisionCapability.DIAGRAM_UNDERSTANDING
        )

        # Test compare_images
        res = await vision_service.compare_images(image, image)
        assert res == "Analysis result"
        req = mock_analyze.call_args[0][0]
        assert req.capability == VisionCapability.COMPARISON
        assert len(req.images) == 2


@pytest.mark.asyncio
async def test_build_prompt(vision_service):
    # Test that capability prompts are added
    req = VisionRequest(
        prompt="User prompt", images=[], capability=VisionCapability.OCR
    )
    prompt = vision_service._build_prompt(req)
    assert "Extract all text" in prompt
    assert "User prompt" in prompt

    # Test JSON mode
    req = VisionRequest(prompt="User prompt", images=[], json_mode=True)
    prompt = vision_service._build_prompt(req)
    assert "Respond only with valid JSON" in prompt


@pytest.mark.asyncio
async def test_missing_api_keys():
    with patch(
        "baselith.core.services.vision.service.get_vision_config"
    ) as mock_config:
        mock_config.return_value.provider = "openai"
        mock_config.return_value.openai_api_key = None
        mock_config.return_value.anthropic_api_key = None
        mock_config.return_value.google_api_key = None
        mock_config.return_value.ollama_url = "http://localhost:11434"
        mock_config.return_value.ollama_model = None

        empty_service = VisionService(
            openai_api_key=None, anthropic_api_key=None, google_api_key=None
        )

        req = VisionRequest(prompt="hi", images=[])

        # OpenAI
        req.provider = VisionProvider.OPENAI
        with pytest.raises(ValueError, match="OpenAI API key"):
            await empty_service.analyze(req)

        # Anthropic
        req.provider = VisionProvider.ANTHROPIC
        with pytest.raises(ValueError, match="Anthropic API key"):
            await empty_service.analyze(req)

        # Google
        req.provider = VisionProvider.GOOGLE
        with pytest.raises(ValueError, match="Google API key"):
            await empty_service.analyze(req)


@pytest.mark.asyncio
async def test_http_client_reused_across_calls(vision_service):
    # The shared httpx.AsyncClient must be constructed once and reused, so
    # repeated analyses don't pay TLS/connection setup per request.
    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client_cls.return_value = mock_client

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        mock_response.raise_for_status = MagicMock()
        mock_client.post.return_value = mock_response

        request = VisionRequest(
            prompt="Describe",
            images=[ImageContent.from_base64("base64_data")],
            provider=VisionProvider.ANTHROPIC,
        )
        await vision_service.analyze(request)
        await vision_service.analyze(request)

        assert mock_client_cls.call_count == 1
        assert mock_client.post.await_count == 2


class _FakeAsyncOpenAI:
    """Captures constructor kwargs; counts instantiations."""

    instances = 0
    last_kwargs: dict = {}

    def __init__(self, **kwargs):
        type(self).instances += 1
        type(self).last_kwargs = kwargs
        self.closed = False

    async def close(self):
        self.closed = True


def _install_fake_openai(monkeypatch):
    import sys
    import types

    _FakeAsyncOpenAI.instances = 0
    _FakeAsyncOpenAI.last_kwargs = {}
    module = types.ModuleType("openai")
    module.AsyncOpenAI = _FakeAsyncOpenAI
    monkeypatch.setitem(sys.modules, "openai", module)


@pytest.mark.asyncio
async def test_openai_client_is_lazy_singleton_with_timeout(
    vision_service, monkeypatch
):
    """A fresh AsyncOpenAI per call leaked its httpx pool and inherited the
    SDK's 600s default timeout; the service now reuses one client built with
    an explicit timeout."""
    _install_fake_openai(monkeypatch)
    first = vision_service._get_openai_client()
    second = vision_service._get_openai_client()
    assert first is second
    assert _FakeAsyncOpenAI.instances == 1
    assert _FakeAsyncOpenAI.last_kwargs["api_key"] == "fake-key"
    assert _FakeAsyncOpenAI.last_kwargs.get("timeout") is not None


@pytest.mark.asyncio
async def test_close_also_closes_openai_client(vision_service, monkeypatch):
    _install_fake_openai(monkeypatch)
    client = vision_service._get_openai_client()
    await vision_service.close()
    assert client.closed is True
    # A later call builds a fresh client (service remains usable).
    assert vision_service._get_openai_client() is not client
