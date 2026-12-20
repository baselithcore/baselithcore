"""Provider instantiation for :class:`~baselith.core.services.llm.service.LLMService`.

Maps an ``LLMConfig`` onto a concrete provider client, applying the shared
timeout policy and failing loudly when a required credential is absent.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import SecretStr

from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.interfaces import LLMProviderProtocol

# Every provider is imported inside the branch that builds it, never at module
# scope. A deployment configures exactly one, but importing this module used to
# import all four SDKs: the anthropic and openai clients alone accounted for
# 0.38 s and roughly 1 800 modules on every `from baselith.core.agent import Agent`,
# whether or not either provider was ever used. ``gemini`` was already lazy for
# the adjacent reason — it is an optional extra — and the rest follow it.
#
# The consequence for tests: patch a provider where it is *defined*
# (``baselith.core.services.llm.providers.openai_provider.OpenAIProvider``), not as an
# attribute of this module, which no longer has one.


def _anthropic_betas(config: Any) -> list[str]:
    """``LLM_ANTHROPIC_BETAS`` as a list; empty for anything that is not one.

    Only a real list counts: a test-double config answers every attribute with
    a truthy object, and that must not become a beta header.
    """
    raw = getattr(config, "anthropic_betas", None)
    if not isinstance(raw, list | tuple):
        return []
    return [str(beta).strip() for beta in raw if str(beta).strip()]


def _parse_header_object(raw: SecretStr | str) -> dict[str, str] | None:
    """Decode the header JSON; ``None`` when it is not an object of strings.

    Its own frame so the decoded text (which may be a credential) is never a
    local of the frame that raises the error a traceback or Sentry reports.
    """
    text = raw.get_secret_value() if isinstance(raw, SecretStr) else raw
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or not all(
        isinstance(name, str) and name.strip() and isinstance(value, str)
        for name, value in data.items()
    ):
        return None
    return data


def _anthropic_extra_headers(config: Any) -> dict[str, str]:
    """``LLM_ANTHROPIC_EXTRA_HEADERS`` decoded; empty when unset.

    Raises:
        LLMProviderError: The value is not a JSON object of string header
            values. The message never quotes the value: it may be a credential.
    """
    raw = getattr(config, "anthropic_extra_headers", None)
    if not isinstance(raw, SecretStr | str):
        return {}
    if not (raw.get_secret_value() if isinstance(raw, SecretStr) else raw).strip():
        return {}
    headers = _parse_header_object(raw)
    if headers is None:
        raise LLMProviderError(
            "LLM_ANTHROPIC_EXTRA_HEADERS must be a JSON object of string header "
            'values, e.g. {"X-Route": "team-a"}'
        )
    return headers


def create_provider(config: Any) -> LLMProviderProtocol:
    """
    Instantiate the concrete LLM provider described by *config*.

    Args:
        config: An ``LLMConfig``-shaped object naming the provider and its
            credentials.

    Returns:
        LLMProviderProtocol: The active provider (OpenAI, Anthropic, etc.).

    Raises:
        LLMProviderError: When the provider is unsupported or a provider that
            requires an API key was configured without one.
    """
    api_key_str = config.api_key.get_secret_value() if config.api_key else None
    request_timeout = getattr(config, "request_timeout", 120.0)
    connect_timeout = getattr(config, "connect_timeout", 5.0)

    if config.provider == "openai":
        if not api_key_str:
            raise LLMProviderError("OpenAI API key is required")
        # ``LLM_OPENAI_API`` picks the wire API; only the exact value
        # ``responses`` leaves Chat Completions (a test-double config answers
        # every attribute with a truthy object, and must not switch it).
        openai_cls: type[Any]
        if getattr(config, "openai_api", "chat") == "responses":
            from baselith.core.services.llm.providers.openai_responses_provider import (
                OpenAIResponsesProvider,
            )

            openai_cls = OpenAIResponsesProvider
        else:
            from baselith.core.services.llm.providers.openai_provider import (
                OpenAIProvider,
            )

            openai_cls = OpenAIProvider

        provider: LLMProviderProtocol = openai_cls(
            api_key=api_key_str,
            request_timeout=request_timeout,
            connect_timeout=connect_timeout,
            # Custom OpenAI-compatible endpoint (Azure gateway, vLLM, LiteLLM,
            # OpenRouter). None keeps the SDK default.
            base_url=getattr(config, "api_base", None),
            reasoning_effort=getattr(config, "openai_reasoning_effort", None),
        )
        return provider
    elif config.provider == "ollama":
        from baselith.core.services.llm.providers.ollama_provider import OllamaProvider

        return OllamaProvider(
            api_base=config.api_base,
            request_timeout=request_timeout,
            connect_timeout=connect_timeout,
        )
    elif config.provider == "vllm":
        from baselith.core.services.llm.credentials import resolve_llm_credential
        from baselith.core.services.llm.providers.vllm_provider import VLLMProvider
        from baselith.core.services.llm.runtime import api_base_for
        from baselith.core.services.llm.vllm_endpoints import vllm_endpoints

        # Only vLLM's own key, never ``api_key``: that field also answers to
        # LLM_OPENAI_API_KEY, so falling back to it sent a hosted OpenAI key to
        # the self-hosted server the moment the default provider became vLLM.
        # The environment's dedicated key wins; a key an operator stored from
        # the admin console (the credential seam) is the fallback, exactly as
        # ``api_key_for`` orders them. The endpoint follows ``api_base_for``.
        return VLLMProvider(
            api_base=api_base_for(config, "vllm"),
            # Several servers: each call is routed to the one serving its model.
            endpoints=vllm_endpoints(config),
            api_key=getattr(config, "vllm_api_key", None)
            or resolve_llm_credential("vllm"),
            request_timeout=request_timeout,
            connect_timeout=connect_timeout,
            native_tools=getattr(config, "vllm_native_tools", True),
            enable_thinking=getattr(config, "vllm_enable_thinking", None),
        )
    elif config.provider == "huggingface":
        from baselith.core.services.llm.providers.huggingface_provider import (
            HuggingFaceProvider,
        )

        return HuggingFaceProvider(
            api_key=api_key_str,
            use_local=config.huggingface_local,
            device=config.huggingface_device,
            torch_dtype=config.huggingface_dtype,
            trust_remote_code=config.huggingface_trust_remote_code,
        )
    elif config.provider == "anthropic":
        backend = getattr(config, "anthropic_backend", "api") or "api"
        if backend == "api" and not api_key_str:
            raise LLMProviderError("Anthropic API key is required")
        from baselith.core.services.llm.providers.anthropic_provider import (
            AnthropicProvider,
        )

        return AnthropicProvider(
            api_key=api_key_str,
            request_timeout=request_timeout,
            connect_timeout=connect_timeout,
            # bedrock/vertex authenticate via the cloud credential chain.
            backend=backend,
            aws_region=getattr(config, "anthropic_aws_region", None),
            vertex_project=getattr(config, "anthropic_vertex_project", None),
            vertex_region=getattr(config, "anthropic_vertex_region", None),
            # Empty by default: the stable endpoint, no beta or extra header.
            betas=_anthropic_betas(config),
            extra_headers=_anthropic_extra_headers(config),
        )
    elif config.provider == "gemini":
        if not api_key_str:
            raise LLMProviderError("Gemini API key is required")
        from baselith.core.services.llm.providers.gemini_provider import GeminiProvider

        return GeminiProvider(
            api_key=api_key_str,
            request_timeout=request_timeout,
        )
    else:
        raise LLMProviderError(f"Unsupported provider: {config.provider}")


__all__ = ["create_provider"]
