"""Eight providers behind one interface, for ``test_provider_conformance``.

Six of them are real: the installed SDK runs and only the network is replaced,
by an ``httpx`` transport that speaks the vendor's format. A parameter the SDK
renames, an error it wraps or a stream it never closes is therefore seen as it
is. Gemini's SDK is an optional extra and the local HuggingFace mode would load
a model, so those two talk to fakes of the objects they call.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from tests.unit.core.services.llm.provider_conformance_wire import (
    ANSWERED_BY,
    INPUT_TOKENS,
    OUTPUT_TOKENS,
    Chat,
    Messages,
    Ollama,
    Responses,
    Sent,
    World,
    transport,
)

_BASE = "http://llm.test"

Build = Callable[[World, pytest.MonkeyPatch], Any]


def _openai(world: World, _: pytest.MonkeyPatch) -> Any:
    from baselith.core.services.llm.providers.openai_provider import OpenAIProvider

    provider = OpenAIProvider(api_key="k")
    provider.client = _openai_client(world, Chat())
    return provider


def _openai_client(world: World, protocol: Chat) -> Any:
    import openai

    return openai.AsyncOpenAI(
        api_key="k",
        base_url=f"{_BASE}/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=transport(world, protocol)),
    )


def _openai_responses(world: World, _: pytest.MonkeyPatch) -> Any:
    from baselith.core.services.llm.providers.openai_responses_provider import (
        OpenAIResponsesProvider,
    )

    provider = OpenAIResponsesProvider(api_key="k")
    provider.client = _openai_client(world, Responses())
    return provider


def _vllm(world: World, _: pytest.MonkeyPatch) -> Any:
    from baselith.core.services.llm.providers.vllm_provider import VLLMProvider

    provider = VLLMProvider(api_base=_BASE)
    provider._clients[provider.endpoints[0]] = _openai_client(world, Chat())
    return provider


def _anthropic(world: World, _: pytest.MonkeyPatch) -> Any:
    import anthropic

    from baselith.core.services.llm.providers.anthropic_provider import (
        AnthropicProvider,
    )

    provider = AnthropicProvider(api_key="k")
    provider.client = anthropic.AsyncAnthropic(
        api_key="k",
        base_url=_BASE,
        max_retries=0,
        http_client=httpx.AsyncClient(transport=transport(world, Messages())),
    )
    return provider


def _ollama(world: World, _: pytest.MonkeyPatch) -> Any:
    from baselith.core.services.llm.providers.ollama_provider import OllamaProvider

    provider = OllamaProvider(api_base=_BASE)
    # ``ollama.AsyncClient`` itself is closed to unit tests, which must not
    # reach the local server; this one has no network to reach it over.
    client = importlib.import_module("ollama._client").AsyncClient
    provider.client = client(host=_BASE, transport=transport(world, Ollama()))
    return provider


def _huggingface(world: World, monkeypatch: pytest.MonkeyPatch) -> Any:
    http = pytest.importorskip("huggingface_hub.utils._http")

    from baselith.core.services.llm.providers.huggingface_provider import (
        HuggingFaceProvider,
    )

    client = httpx.Client(transport=transport(world, Chat()))
    monkeypatch.setattr(http, "_GLOBAL_CLIENT", client)
    return HuggingFaceProvider(api_key="k")


class APIError(Exception):
    """google-genai's error: it is told apart by its name and its ``code``."""

    def __init__(self, code: int) -> None:
        super().__init__(f"{code} refused")
        self.code = code
        self.response = httpx.Response(code, headers={"retry-after": "7"})


def _gemini(world: World, _: pytest.MonkeyPatch) -> Any:
    from baselith.core.services.llm.providers.gemini_provider import GeminiProvider

    def reply(text: str | None, answered: int = OUTPUT_TOKENS) -> SimpleNamespace:
        # Every chunk carries the counts so far; the last one's are billed.
        usage = SimpleNamespace(
            prompt_token_count=INPUT_TOKENS, candidates_token_count=answered
        )
        return SimpleNamespace(
            text=text,
            function_calls=[],
            usage_metadata=usage,
            model_version=ANSWERED_BY,
        )

    def receive(contents: str, config: dict[str, Any]) -> None:
        sent = Sent(
            system=config.get("system_instruction"),
            prompt=contents,
            temperature=config.get("temperature"),
            max_tokens=config.get("max_output_tokens"),
            top_p=config.get("top_p"),
            seed=config.get("seed"),
            raw=json.dumps(config),
        )
        world.sent.append(sent)
        if isinstance(world.failure, int):
            raise APIError(world.failure)
        if world.failure is not None:
            raise world.failure

    async def generate(*, model: str, contents: str, config: Any) -> SimpleNamespace:
        receive(contents, config)
        return reply("".join(world.texts))

    async def chunks() -> AsyncIterator[SimpleNamespace]:
        try:
            for _ in world.thoughts():
                yield reply(None, answered=0)
                await asyncio.sleep(world.pause)
            for text in world.text():
                yield reply(text, answered=1)
                await asyncio.sleep(world.pause)
            yield reply(None)
        finally:
            world.released = True

    async def stream(*, model: str, contents: str, config: Any) -> Any:
        receive(contents, config)
        return chunks()

    provider = GeminiProvider(api_key="k")
    models = SimpleNamespace(generate_content=generate, generate_content_stream=stream)
    provider._client = SimpleNamespace(aio=SimpleNamespace(models=models))
    return provider


class _Tokenizer:
    chat_template = "{{ messages }}"

    def apply_chat_template(
        self, messages: Any, *, tokenize: bool = True, **_: Any
    ) -> Any:
        if tokenize:
            return _Inputs(input_ids=messages)
        return "\n".join(message["content"] for message in messages)


class _Inputs(dict[str, Any]):
    def to(self, _device: str) -> _Inputs:
        return self


class _Streamer(list[str]):
    """``TextIteratorStreamer`` once the generation has finished."""

    def __init__(self, *_: Any, **__: Any) -> None:
        super().__init__()
        self._done = False

    def end(self) -> None:
        self._done = True

    def __iter__(self) -> Iterator[str]:
        while not self._done:
            time.sleep(0.001)
        return super().__iter__()


def _huggingface_local(world: World, monkeypatch: pytest.MonkeyPatch) -> Any:
    from baselith.core.services.llm.providers.huggingface_provider import (
        HuggingFaceProvider,
    )

    seeds: list[int] = []
    torch = SimpleNamespace(manual_seed=seeds.append)
    monkeypatch.setitem(sys.modules, "torch", torch)
    transformers = SimpleNamespace(TextIteratorStreamer=_Streamer)
    monkeypatch.setitem(sys.modules, "transformers", transformers)

    def receive(messages: Any, options: dict[str, Any]) -> None:
        sent = Chat().read({"messages": messages, **options})
        sent.max_tokens = options.get("max_new_tokens")
        sent.seed = seeds[-1] if seeds else None
        sent.raw = json.dumps(messages)
        world.sent.append(sent)
        if isinstance(world.failure, Exception):
            raise world.failure

    def generate(*, input_ids: Any, streamer: _Streamer, **options: Any) -> None:
        receive(input_ids, options)
        streamer.extend(world.texts)
        streamer.end()

    class _Pipeline:
        tokenizer = _Tokenizer()
        model = SimpleNamespace(device="cpu", generate=staticmethod(generate))

        def __call__(self, messages: Any, **options: Any) -> list[dict[str, Any]]:
            receive(messages, options)
            return [{"generated_text": "".join(world.texts)}]

    provider = HuggingFaceProvider(use_local=True)
    provider._local_pipeline = _Pipeline()
    provider._current_model = "m"
    return provider


@dataclass(frozen=True)
class Target:
    """A provider, in one of the ways it can be configured."""

    name: str
    build: Build
    model: str = "m"
    #: Sent with every call.
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def breaker(self) -> str:
        return f"{self.name.split('_')[0]}_provider"


#: With its template's thinking off, vLLM has no inline reasoning to wait for
#: and hands text on as it comes.
_NO_THINKING = {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}

TARGETS = [
    Target("anthropic", _anthropic, "claude-haiku-4-5"),
    Target("gemini", _gemini),
    Target("huggingface", _huggingface, _BASE),
    Target("huggingface_local", _huggingface_local),
    Target("ollama", _ollama),
    Target("openai", _openai, "gpt-4o"),
    Target("openai_responses", _openai_responses, "gpt-4o"),
    Target("vllm", _vllm, extra=_NO_THINKING),
]

#: Model families with sampling rules of their own.
FAMILIES = [
    Target("anthropic_modern", _anthropic, "claude-opus-5-6"),
    Target("openai_reasoning", _openai, "gpt-5"),
]
