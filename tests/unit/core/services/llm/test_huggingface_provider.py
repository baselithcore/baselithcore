"""
Tests for baselith/core/services/llm/providers/huggingface_provider.py

Tests HuggingFace LLM provider with mocked API calls.
"""

import asyncio
import sys
from collections.abc import Iterator
from queue import Queue
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.providers.huggingface_provider import (
    HuggingFaceProvider,
)


class TestHuggingFaceProviderInit:
    """Tests for HuggingFaceProvider initialization."""

    def test_init_with_api_key(self):
        """Verify provider initializes with API key for Inference API mode."""
        provider = HuggingFaceProvider(api_key="hf_test_token")

        # Credential is stored wrapped (SecretStr) to avoid repr/Sentry leaks.
        assert provider._api_key is not None
        assert provider._api_key.get_secret_value() == "hf_test_token"
        assert provider.use_local is False

    def test_init_without_api_key_for_inference_raises(self):
        """Verify provider raises error without API key in Inference API mode."""
        with patch("baselith.core.config.services.get_llm_config") as mock_get_config:
            mock_get_config.return_value.api_key = None
            with patch.dict("os.environ", {}, clear=True):
                with pytest.raises(LLMProviderError) as exc_info:
                    HuggingFaceProvider(api_key=None, use_local=False)

        assert "API key is required" in str(exc_info.value)

    def test_init_local_mode_without_api_key(self):
        """Verify local mode doesn't require API key."""
        # Local mode should not raise even without API key
        provider = HuggingFaceProvider(use_local=True)

        assert provider.use_local is True

    def test_init_with_custom_device(self):
        """Verify custom device setting is stored."""
        provider = HuggingFaceProvider(use_local=True, device="cuda")

        assert provider.device == "cuda"

    def test_init_with_custom_dtype(self):
        """Verify custom dtype setting is stored."""
        provider = HuggingFaceProvider(use_local=True, torch_dtype="float16")

        assert provider.torch_dtype == "float16"


def _reply(text: str) -> SimpleNamespace:
    """A chat completion without token counts."""
    message = SimpleNamespace(content=text)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)


def _chunks(*texts: str) -> Iterator[SimpleNamespace]:
    for text in texts:
        delta = SimpleNamespace(content=text)
        yield SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)


@pytest.fixture
def client():
    """The hub client every hosted request of the test is made with."""
    mock = MagicMock()
    with patch.object(HuggingFaceProvider, "_new_client", return_value=mock):
        yield mock


class TestHuggingFaceProviderGenerateInferenceAPI:
    """Tests for HuggingFaceProvider.generate with Inference API."""

    async def test_generate_returns_content_and_tokens(self, client):
        """Verify generate returns tuple of content and tokens."""
        client.chat_completion.return_value = _reply("  Hello, world!  ")

        content, tokens = await HuggingFaceProvider(api_key="hf_test").generate(
            "Test prompt", model="mistralai/Mistral-7B"
        )

        assert content == "Hello, world!"
        assert tokens > 0
        client.chat_completion.assert_called_once()
        client.close.assert_called_once()

    async def test_generate_with_json_mode(self, client):
        """Verify generate appends JSON instruction in json_mode."""
        client.chat_completion.return_value = _reply('{"key": "value"}')

        await HuggingFaceProvider(api_key="hf_test").generate(
            "Prompt", model="model", json_mode=True
        )

        (message,) = client.chat_completion.call_args.kwargs["messages"]
        assert message["content"].startswith("Prompt")
        assert "JSON" in message["content"]

    async def test_generate_raises_on_error(self, client):
        """Verify generate raises LLMProviderError on exception."""
        client.chat_completion.side_effect = Exception("API error")

        with pytest.raises(LLMProviderError, match="HuggingFace error"):
            await HuggingFaceProvider(api_key="hf_test").generate(
                "Prompt", model="model"
            )
        client.close.assert_called_once()


class _Inputs(dict):
    def to(self, device: str) -> "_Inputs":
        self["device"] = device
        return self


class _Streamer:
    """The part of ``TextIteratorStreamer`` the provider relies on."""

    def __init__(self, tokenizer, skip_prompt, skip_special_tokens) -> None:
        self._pieces: Queue[str | None] = Queue()

    def put(self, text: str) -> None:
        self._pieces.put(text)

    def end(self) -> None:
        self._pieces.put(None)

    def __iter__(self) -> Iterator[str]:
        return iter(self._pieces.get, None)


def _local(monkeypatch, generate=None, *, template=None) -> HuggingFaceProvider:
    """A local provider around a fake pipeline.

    Args:
        generate: Stands in for ``model.generate``.
        template: Renders the chat template; ``None`` for a base model, which
            has none.
    """
    monkeypatch.setitem(
        sys.modules, "transformers", SimpleNamespace(TextIteratorStreamer=_Streamer)
    )

    class _Tokenizer:
        chat_template = "{{ messages }}" if template else None

        def __call__(self, text, return_tensors):
            return _Inputs(input_ids=text)

        def apply_chat_template(self, messages, tokenize=True, **kwargs):
            rendered = template(messages)
            return _Inputs(input_ids=messages) if tokenize else rendered

    pipe = MagicMock(return_value=[{"generated_text": "  Hello from local!  "}])
    pipe.tokenizer = _Tokenizer()
    pipe.model = SimpleNamespace(device="cpu", generate=generate)
    provider = HuggingFaceProvider(use_local=True)
    provider._local_pipeline = pipe
    provider._current_model = "m"
    return provider


def _renders_everything(messages) -> str:
    return " ".join(message["content"] for message in messages)


def _refuses_system(messages) -> str:
    if messages[0]["role"] == "system":
        raise ValueError("System role not supported")
    return _renders_everything(messages)


def _ignores_system(messages) -> str:
    return messages[-1]["content"]


SYSTEM = {"role": "system", "content": "be brief"}
QUESTION = {"role": "user", "content": "why?"}
BOTH = {"role": "user", "content": "be brief\n\nwhy?"}


class TestHuggingFaceProviderGenerateLocal:
    """Tests for HuggingFaceProvider.generate with local transformers."""

    async def test_generate_local_returns_content_and_tokens(self, monkeypatch):
        """Verify local generate returns tuple of content and tokens."""
        provider = _local(monkeypatch)

        content, tokens = await provider.generate("Test prompt", model="m")

        assert content == "Hello from local!"
        assert tokens > 0

    async def test_generate_local_with_json_mode(self, monkeypatch):
        """Verify local generate appends JSON instruction in json_mode."""
        provider = _local(monkeypatch)

        await provider.generate("Prompt", model="m", json_mode=True)

        assert "JSON" in provider._local_pipeline.call_args[0][0]

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize(
        ("template", "handed"),
        [
            (_renders_everything, [SYSTEM, QUESTION]),
            (_refuses_system, [BOTH]),
            (_ignores_system, [BOTH]),
            (None, "be brief\n\nwhy?"),
        ],
    )
    async def test_the_instructions_reach_every_kind_of_model(
        self, monkeypatch, template, handed, stream
    ):
        """A chat template that has no system role, or no template at all."""
        given = []

        def generate(*, input_ids, streamer, **_):
            given.append(input_ids)
            streamer.end()

        provider = _local(monkeypatch, generate, template=template)

        if stream:
            _ = [
                p
                async for p in provider.generate_stream("why?", "m", system="be brief")
            ]
        else:
            await provider.generate("why?", "m", system="be brief")
            given.append(provider._local_pipeline.call_args[0][0])

        assert given == [handed]

    async def test_zero_temperature_is_greedy(self, monkeypatch):
        """Sampling parameters mean nothing to a greedy generation."""
        provider = _local(monkeypatch)

        await provider.generate("why?", "m", temperature=0, top_p=0.5, seed=1)

        sent = provider._local_pipeline.call_args.kwargs
        assert sent["do_sample"] is False
        assert not {"temperature", "top_p"} & set(sent)

    @pytest.mark.parametrize(
        "generated",
        ["hi", ["ignored", "hi"], [{"role": "assistant", "content": "hi"}]],
    )
    async def test_the_reply_is_read_in_any_shape(self, monkeypatch, generated):
        """A pipeline answers a conversation with text or with messages."""
        provider = _local(monkeypatch)
        provider._local_pipeline.return_value = [{"generated_text": generated}]

        assert (await provider.generate("why?", "m"))[0] == "hi"


class TestHuggingFaceProviderGenerateStream:
    """Tests for HuggingFaceProvider.generate_stream method."""

    async def test_generate_stream_yields_chunks(self, client):
        """Verify generate_stream yields content chunks."""
        client.chat_completion.return_value = _chunks("Hello", " world", "!")
        provider = HuggingFaceProvider(api_key="hf_test")

        chunks = [chunk async for chunk in provider.generate_stream("Prompt", "model")]

        assert [text for text, _ in chunks] == ["Hello", " world", "!"]

    async def test_generate_stream_accumulates_tokens(self, client):
        """Verify generate_stream accumulates token counts."""
        client.chat_completion.return_value = _chunks("A", "B")
        provider = HuggingFaceProvider(api_key="hf_test")

        chunks = [chunk async for chunk in provider.generate_stream("Prompt", "model")]

        # Second chunk should have more accumulated tokens than first
        assert chunks[1][1] >= chunks[0][1]

    async def test_generate_stream_raises_on_error(self, client):
        """Verify generate_stream raises LLMProviderError on exception."""
        client.chat_completion.side_effect = Exception("Stream error")
        provider = HuggingFaceProvider(api_key="hf_test")

        with pytest.raises(LLMProviderError, match="streaming error"):
            _ = [chunk async for chunk in provider.generate_stream("Prompt", "model")]

    async def test_a_local_generation_that_fails_ends_the_stream(self, monkeypatch):
        """The streamer alone would wait for the next piece forever."""

        def generate(*, streamer, **_):
            streamer.put("Hel")
            raise RuntimeError("out of memory")

        provider = _local(monkeypatch, generate)
        pieces = []

        with pytest.raises(LLMProviderError, match="out of memory"):
            async with asyncio.timeout(5):
                async for text, _ in provider.generate_stream("why?", "m"):
                    pieces.append(text)

        assert pieces == ["Hel"]


class TestHuggingFaceProviderImportError:
    """Tests for handling missing dependencies."""

    def test_init_without_huggingface_hub_raises(self):
        """Verify appropriate error when huggingface-hub is not installed."""
        with patch.dict("sys.modules", {"huggingface_hub": None}):
            # The client is built by the first request, so that is what fails.
            provider = HuggingFaceProvider(api_key="hf_test")
            with pytest.raises(LLMProviderError, match="huggingface-hub is required"):
                provider._generate_inference_api("prompt", "model")
