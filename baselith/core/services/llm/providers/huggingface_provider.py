"""
HuggingFace provider implementation.

Supports both HuggingFace Inference API (cloud) and local transformers.
"""

import asyncio
import os
import threading
from collections.abc import AsyncIterator, Generator, Iterator
from contextlib import contextmanager
from typing import Any

from pydantic import SecretStr

from baselith.core.observability.logging import get_logger
from baselith.core.resilience.circuit_breaker import get_circuit_breaker
from baselith.core.resilience.dependency_timeout import restart_dependency_timeout
from baselith.core.services.llm.cost_control import estimate_tokens
from baselith.core.services.llm.errors import map_provider_exception, safe_error_text
from baselith.core.services.llm.exceptions import LLMProviderError, describe_exception
from baselith.core.services.llm.providers._huggingface_request import (
    chat_messages,
    chat_parameters,
    local_parameters,
    local_prompt,
    prompt_estimate,
    stream_local,
    text_of,
)
from baselith.core.services.llm.tool_calling import LLMResult
from baselith.core.services.llm.usage import Usage, publish_usage, reported_model

logger = get_logger(__name__)

_BREAKER = "huggingface_provider"


class HuggingFaceProvider:
    """
    HuggingFace LLM provider.

    Supports two modes:
    - Inference API: Uses HuggingFace's hosted inference endpoints
    - Local: Loads models directly using transformers library

    Example:
        # Using Inference API
        provider = HuggingFaceProvider(api_key="hf_xxx")
        response, tokens = await provider.generate(
            "Hello, world!",
            model="mistralai/Mistral-7B-Instruct-v0.3"
        )

        # Using local transformers
        provider = HuggingFaceProvider(use_local=True, device="cuda")
        response, tokens = await provider.generate(
            "Hello, world!",
            model="microsoft/Phi-3-mini-4k-instruct"
        )
    """

    # No native tool-calling API: tool/structured requests route through the
    # service's prompt-coercion fallback (baselith.core.services.llm.structured).
    supports_native_tools: bool = False

    def __init__(
        self,
        api_key: str | None = None,
        use_local: bool = False,
        device: str = "auto",
        torch_dtype: str = "auto",
        trust_remote_code: bool = False,
        cache_dir: str | None = None,
    ):
        """
        Initialize HuggingFace provider.

        Args:
            api_key: HuggingFace API token (required for Inference API)
            use_local: If True, use local transformers instead of Inference API
            device: Device for local models ("auto", "cpu", "cuda", "mps")
            torch_dtype: Torch dtype for local models ("auto", "float16", "bfloat16", "float32")
            trust_remote_code: Whether to trust remote code for local models
            cache_dir: Directory for model cache
        """
        self.use_local = use_local
        self.device = device
        self.torch_dtype = torch_dtype
        self.trust_remote_code = trust_remote_code
        self.cache_dir = cache_dir

        # API key handling — prefer explicit param, then baselith.core.config, then env fallback
        from baselith.core.config.services import get_llm_config

        _cfg_key = get_llm_config().api_key
        _raw_key = (
            api_key
            or (_cfg_key.get_secret_value() if _cfg_key else None)
            or os.environ.get("HF_TOKEN")
        )
        # Keep the token wrapped so it never appears in repr()/tracebacks/Sentry
        # frames; unwrap only at the InferenceClient boundary.
        self._api_key: SecretStr | None = SecretStr(_raw_key) if _raw_key else None

        if not self.use_local and not self._api_key:
            raise LLMProviderError(
                "HuggingFace API key is required for Inference API mode. "
                "Set HF_TOKEN environment variable or pass api_key parameter."
            )

        # Loaded on first use.
        self._local_pipeline: Any | None = None
        self._current_model: str | None = None

        logger.info(
            f"Initialized HuggingFace provider (mode={'local' if use_local else 'inference_api'})"
        )

    def _new_client(self) -> Any:
        """
        Build a HuggingFace Inference Client for cloud-based generation.

        Raises:
            LLMProviderError: If the 'huggingface_hub' library is missing.
        """
        try:
            from huggingface_hub import InferenceClient
        except ImportError as e:
            raise LLMProviderError(
                "huggingface-hub is required. Install with: pip install huggingface-hub"
            ) from e

        from baselith.core.config.services import get_llm_config

        token = self._api_key.get_secret_value() if self._api_key else None
        # Explicit deadline: the hub client's default waits indefinitely
        # on a hung endpoint, pinning the worker thread driving it.
        return InferenceClient(token=token, timeout=get_llm_config().request_timeout)

    @contextmanager
    def _client(self) -> Iterator[Any]:
        """A client for one request.

        The hub client releases the responses it opened only when it is closed,
        so a shared one would keep every stream that was not read to the end.
        Building one is cheap: the connections are pooled by the hub library.
        """
        client = self._new_client()
        try:
            yield client
        finally:
            client.close()

    async def close(self) -> None:
        """Close the provider connection."""
        pass

    def _get_local_pipeline(self, model: str) -> Any:
        """
        Get or create a local transformers pipeline for the given model.

        Args:
            model: Model name/ID to load.

        Returns:
            Any: The initialized transformers pipeline.

        Raises:
            LLMProviderError: If transformers dependencies are missing or loading fails.
        """
        if self._local_pipeline is not None and self._current_model == model:
            return self._local_pipeline

        try:
            import torch
            from transformers import AutoModelForCausalLM, AutoTokenizer, pipeline

            # Determine torch dtype
            dtype_map = {
                "auto": "auto",
                "float16": torch.float16,
                "bfloat16": torch.bfloat16,
                "float32": torch.float32,
            }
            torch_dtype = dtype_map.get(self.torch_dtype, "auto")

            logger.info(f"Loading local model: {model} (device={self.device})")

            # Load tokenizer and model
            tokenizer = AutoTokenizer.from_pretrained(  # nosec B615
                model,
                trust_remote_code=self.trust_remote_code,
                cache_dir=self.cache_dir,
            )

            model_instance = AutoModelForCausalLM.from_pretrained(  # nosec B615
                model,
                torch_dtype=torch_dtype,
                device_map=self.device if self.device != "auto" else "auto",
                trust_remote_code=self.trust_remote_code,
                cache_dir=self.cache_dir,
            )

            self._local_pipeline = pipeline(
                "text-generation",
                model=model_instance,
                tokenizer=tokenizer,
            )
            self._current_model = model

            logger.info(f"Successfully loaded model: {model}")
            return self._local_pipeline

        except ImportError as e:
            raise LLMProviderError(
                "transformers and torch are required for local mode. "
                "Install with: pip install transformers torch accelerate"
            ) from e
        except Exception as e:
            logger.error(f"Failed to load local model {model}: {describe_exception(e)}")
            raise LLMProviderError(
                f"Failed to load model {model}: {safe_error_text(e)}"
            ) from e

    @staticmethod
    def _record_usage(kwargs: dict[str, Any], usage: Usage) -> None:
        """Publish the reply's token counts to the caller's sink, if any.

        Called on the event loop only: a worker thread outlives a caller who
        left, and the sink may be serving another request by then.
        """
        publish_usage(kwargs, usage)

    @get_circuit_breaker(_BREAKER)
    async def generate(
        self, prompt: str, model: str, json_mode: bool = False, **kwargs: Any
    ) -> tuple[str, int]:
        """
        Generate a response using HuggingFace.

        Args:
            prompt: Input prompt
            model: Model name/ID (e.g., 'mistralai/Mistral-7B-Instruct-v0.3')
            json_mode: Whether to request JSON output (best-effort)
            **kwargs: ``system``, ``temperature``, ``max_tokens``, ``top_p``,
                ``seed`` and ``usage_sink``.

        Returns:
            Tuple of (response_text, tokens_used)
        """
        run = self._generate_local if self.use_local else self._generate_inference_api
        content, tokens, usage = await asyncio.to_thread(
            run, prompt, model, json_mode, **kwargs
        )
        self._record_usage(kwargs, usage)
        return content, tokens

    async def generate_structured(self, *args: Any, **kwargs: Any) -> LLMResult:
        """Not supported: HuggingFace has no native tool-calling API.

        Present only to satisfy ``LLMProviderProtocol``. ``supports_native_tools``
        is ``False``, so the service always routes tool/structured requests for
        this provider through the prompt-coercion fallback and never calls this.
        """
        raise NotImplementedError(
            "HuggingFaceProvider has no native tool-calling; use the "
            "prompt-coercion fallback (supports_native_tools is False)."
        )

    def _generate_inference_api(
        self, prompt: str, model: str, json_mode: bool = False, **kwargs: Any
    ) -> tuple[str, int, Usage]:
        """
        Execute a request via the HuggingFace Inference API.

        Args:
            prompt: Input text.
            model: Model ID.
            json_mode: Whether to prefer JSON output.
            **kwargs: As for :meth:`generate`.

        Returns:
            tuple[str, int, Usage]: Response text, token total (estimated when
            the endpoint reports none) and the reported counts.
        """
        try:
            messages = chat_messages(prompt, kwargs.get("system"), json_mode)
            with self._client() as client:
                response = client.chat_completion(
                    messages=messages,
                    model=model,
                    **chat_parameters(kwargs),
                )
            content = (response.choices[0].message.content or "").strip()
            usage = Usage.from_openai(
                getattr(response, "usage", None), model=reported_model(response)
            )
            estimate = prompt_estimate(messages) + estimate_tokens(content)
            return content, usage.total or estimate, usage

        except Exception as e:
            logger.error(f"HuggingFace Inference API error: {describe_exception(e)}")
            raise map_provider_exception(e, provider="HuggingFace") from e

    def _generate_local(
        self, prompt: str, model: str, json_mode: bool = False, **kwargs: Any
    ) -> tuple[str, int, Usage]:
        """
        Execute generation using a local transformers model.

        Args:
            prompt: Input text.
            model: Model ID.
            json_mode: Whether to prefer JSON output.
            **kwargs: As for :meth:`generate`.

        Returns:
            tuple[str, int, Usage]: Response text, token estimate and an empty
            record (the pipeline reports no counts).
        """
        try:
            pipe = self._get_local_pipeline(model)
            messages = chat_messages(prompt, kwargs.get("system"), json_mode)
            outputs = pipe(
                local_prompt(pipe.tokenizer, messages),
                return_full_text=False,
                **local_parameters(kwargs),
            )
            content = text_of(outputs[0]["generated_text"]).strip()
            tokens = prompt_estimate(messages) + estimate_tokens(content)
            return content, tokens, Usage()

        except Exception as e:
            logger.error(f"HuggingFace local generation error: {describe_exception(e)}")
            raise map_provider_exception(
                e, provider="HuggingFace", action="local"
            ) from e

    @get_circuit_breaker(_BREAKER)
    async def generate_stream(
        self, prompt: str, model: str, **kwargs: Any
    ) -> AsyncIterator[tuple[str, int]]:
        """
        Generate a streaming response using HuggingFace.

        Bridges the synchronous generators through a worker thread and an
        asyncio queue: the event loop is never blocked and each chunk is
        yielded as soon as the model produces it — materializing the sync
        generator first would delay the first chunk until the full
        generation completed.

        Args:
            prompt: Input prompt
            model: Model name/ID
            **kwargs: As for :meth:`generate`.

        Yields:
            Tuples of (chunk_text, accumulated_tokens); the last one, without
            text, carries the endpoint's own count when it reports one.
        """
        if self.use_local:
            sync_gen = self._generate_stream_local
        else:
            sync_gen = self._generate_stream_inference_api

        loop = asyncio.get_running_loop()
        # Unbounded queue: it holds at most the text of one reply. ``None``
        # marks normal completion; exceptions are forwarded and re-raised.
        queue: asyncio.Queue[tuple[str, int] | Usage | BaseException | None] = (
            asyncio.Queue()
        )
        abandoned = threading.Event()

        def _produce() -> None:
            last: BaseException | None = None
            chunks = sync_gen(prompt, model, **kwargs)
            try:
                for chunk in chunks:
                    if abandoned.is_set():
                        break
                    loop.call_soon_threadsafe(queue.put_nowait, chunk)
            except BaseException as exc:  # silent-ok: raised by the consumer
                last = exc
            finally:
                chunks.close()
            if not abandoned.is_set():
                loop.call_soon_threadsafe(queue.put_nowait, last)

        loop.run_in_executor(None, _produce)
        try:
            while (item := await queue.get()) is not None:
                if isinstance(item, BaseException):
                    raise item
                restart_dependency_timeout()
                if isinstance(item, Usage):
                    self._record_usage(kwargs, item)
                    if not item.is_empty:
                        yield "", item.total
                elif item[0]:
                    yield item
        finally:
            # A blocking read cannot be interrupted: the worker lets go of the
            # connection at the next piece of text it receives.
            abandoned.set()

    def _generate_stream_inference_api(
        self, prompt: str, model: str, **kwargs: Any
    ) -> Generator[tuple[str, int] | Usage]:
        """
        Execute a streaming request via the HuggingFace Inference API.

        Args:
            prompt: Input text.
            model: Model ID.
            **kwargs: As for :meth:`generate`.

        Yields:
            Incremental text with the running token count (empty text for a
            chunk that only shows the model at work), then the reported usage.
        """
        try:
            # Estimate prompt tokens once; accumulate per-delta instead of
            # re-tokenizing the full accumulated text on every chunk.
            messages = chat_messages(prompt, kwargs.get("system"))
            tokens = prompt_estimate(messages)
            named = False
            with self._client() as client:
                for chunk in client.chat_completion(
                    messages=messages,
                    model=model,
                    stream=True,
                    stream_options={"include_usage": True},
                    **chat_parameters(kwargs),
                ):
                    text = chunk.choices[0].delta.content if chunk.choices else None
                    tokens += estimate_tokens(text) if text else 0
                    yield text or "", tokens
                    usage = Usage.from_openai(
                        getattr(chunk, "usage", None), model=reported_model(chunk)
                    )
                    # The first one names the model, the last one has the counts.
                    if not usage.is_empty or (usage.response_model and not named):
                        named = True
                        yield usage

        except Exception as e:
            logger.error(f"HuggingFace streaming error: {describe_exception(e)}")
            raise map_provider_exception(
                e, provider="HuggingFace", action="streaming"
            ) from e

    def _generate_stream_local(
        self, prompt: str, model: str, **kwargs: Any
    ) -> Generator[tuple[str, int] | Usage]:
        """Stream a local model's reply; takes and yields what the hosted one does."""
        try:
            # Reuse the cached pipeline instead of reloading the model and
            # tokenizer on every request.
            pipe = self._get_local_pipeline(model)
            messages = chat_messages(prompt, kwargs.get("system"))
            tokens = prompt_estimate(messages)
            for text in stream_local(pipe, messages, local_parameters(kwargs)):
                tokens += estimate_tokens(text)
                yield text, tokens

        except Exception as e:
            logger.error(f"HuggingFace local streaming error: {describe_exception(e)}")
            raise map_provider_exception(
                e, provider="HuggingFace", action="local streaming"
            ) from e
