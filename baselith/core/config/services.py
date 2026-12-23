"""
Service-level configuration for BaselithCore internal engines.

This module houses the configuration schemas for primary external-facing
services:
- LLM (Large Language Models): OpenAI, Ollama, Anthropic, etc.
- VectorStore: High-performance semantic search (Qdrant).
- Chat: Orchestration parameters for RAG and conversation history.
- Specialized: Vision, Voice (TTS/STT), and Fine-tuning.
"""

import logging
from typing import Any, Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import SettingsConfigDict

from baselith.core.config._llm_ext import LLMExtensionSettings

# Re-exported for backwards compatibility: the multimodal schemas used to live
# here, and `baselith.core.config` still resolves them through this module.
from baselith.core.config.multimodal import (
    FineTuningConfig,
    VisionConfig,
    VoiceConfig,
    get_finetuning_config,
    get_vision_config,
    get_voice_config,
)
from baselith.core.config.overrides import overridable

# NOTE: Using direct logging.getLogger() here instead of baselith.core.observability.logging.get_logger()
# This is intentional: config modules initialize during framework bootstrap, before the
# observability infrastructure is fully set up. Direct logging prevents circular dependencies.
logger = logging.getLogger(__name__)


class LLMConfig(LLMExtensionSettings):
    """
    Configuration for Large Language Model providers.

    Manages connection parameters, generation hyper-parameters (temperature),
    and semantic search-based response caching.
    """

    # ``env_ignore_empty`` matters for the credential fields below: they read
    # from an ``AliasChoices`` list, and a blank ``LLM_ANTHROPIC_API_KEY=`` line
    # would otherwise *win* the lookup and shadow the SDK-standard
    # ``ANTHROPIC_API_KEY`` that actually carries the key.
    model_config = SettingsConfigDict(
        env_prefix="LLM_",
        case_sensitive=False,
        extra="ignore",
        env_ignore_empty=True,
    )

    # The backend provider to route LLM requests to.
    provider: Literal[
        "openai", "ollama", "huggingface", "anthropic", "gemini", "vllm"
    ] = Field(
        default="ollama",
        description=(
            "LLM provider (openai, ollama, huggingface, anthropic, gemini, or vllm)"
        ),
    )

    # The specific model family/version (e.g., 'gpt-4o', 'llama3.2', 'claude-3-opus').
    model: str = Field(default="llama3.2", description="Model name to use")

    # API credentials. If None, service might depend on local environment or local proxy.
    api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_API_KEY", "LLM_OPENAI_API_KEY"),
        description="API key for provider",
    )

    # Custom endpoint for self-hosted or proxied LLMs (like Ollama or vLLM).
    # This one belongs to the *default* ``provider`` above — see
    # ``baselith.core.services.llm.runtime.api_base_for`` for why that matters the
    # moment a per-plugin policy routes a call somewhere else.
    api_base: str | None = Field(
        default=None,
        description=(
            "Base URL for the default provider's API. For openai this reaches "
            "any OpenAI-compatible server (Azure OpenAI gateway, vLLM, LiteLLM, "
            "OpenRouter); empty keeps the SDK default (api.openai.com)."
        ),
    )

    # == Per-provider endpoints (central LLM policy) ==
    # ``api_base`` above belongs to the default ``provider``. When a per-plugin
    # LLM policy routes a call to a *different* provider, handing it that URL
    # points it at the wrong server — an OpenAI-compatible gateway answering
    # nothing on Ollama's ``/api/chat``, which reads as a hang, not a
    # misconfiguration. Dedicated fields keep each provider's endpoint its own.
    # Deliberately NOT aliased to ``OLLAMA_HOST``: that variable is commonly
    # exported machine-wide, and folding it in here would let it outrank an
    # explicit ``LLM_API_BASE`` on an Ollama-default deployment. It stays the
    # last resort inside ``baselith.core.services.llm.runtime.api_base_for``.
    ollama_api_base: str | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_OLLAMA_API_BASE"),
        description=(
            "Dedicated Ollama endpoint. Set it when Ollama is NOT the default "
            "provider but a per-plugin LLM policy pins some plugin to it: "
            "LLM_API_BASE belongs to the default provider, and handing it to "
            "Ollama would aim those calls at the wrong server. Falls back to "
            "LLM_API_BASE (only when LLM_PROVIDER=ollama), then OLLAMA_HOST, "
            "then http://localhost:11434."
        ),
    )

    # == vLLM (self-hosted, OpenAI-compatible server) ==
    # Same per-provider rule as Ollama: the endpoint is vLLM's own, so a
    # deployment defaulting to a hosted provider can still pin a plugin (or a
    # fallback stage) to its GPU box. There is no default: vLLM listens on
    # :8000 out of the box, which is also this backend's port.
    vllm_api_base: str | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_VLLM_API_BASE"),
        description=(
            "vLLM OpenAI-compatible endpoint (`http://gpu-host:8000/v1`; /v1 is "
            "appended when missing). Falls back to LLM_API_BASE only when "
            "LLM_PROVIDER=vllm. Required for vLLM: there is no default."
        ),
    )
    vllm_endpoints: str | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_VLLM_ENDPOINTS"),
        description=(
            "Several vLLM servers, one per model: comma-separated OpenAI roots, "
            "one per server (e.g. `http://gpu:8002/v1`). Calls name a model and "
            "go to the server whose /v1/models serves it; LLM_VLLM_API_BASE is "
            "the one-server form of the same setting."
        ),
    )
    vllm_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_VLLM_API_KEY", "VLLM_API_KEY"),
        description=(
            "The key the vLLM server was started with (--api-key / "
            "VLLM_API_KEY). Leave empty for a keyless server."
        ),
    )
    vllm_native_tools: bool = Field(
        default=True,
        validation_alias=AliasChoices("LLM_VLLM_NATIVE_TOOLS"),
        description=(
            "Whether the vLLM server supports native tool calling (started "
            "with --enable-auto-tool-choice --tool-call-parser <parser>). Set "
            "false to use prompt-coerced tool calls instead."
        ),
    )

    # == Per-provider credentials (central LLM policy) ==
    # `api_key` above belongs to the *default* `provider`. When a per-plugin
    # LLM policy routes a call to a different provider, that provider's key is
    # read from these dedicated fields (each honours the SDK-standard env var).
    # Keys stay in configuration — a policy names a provider, never a secret.
    anthropic_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"),
        description=(
            "Dedicated Anthropic key for the per-plugin LLM policy. LLM_API_KEY "
            "belongs to LLM_PROVIDER; a plugin pinned to another provider is "
            "served by that provider's own key. Blank means the provider is "
            "reported as not configured."
        ),
    )

    # == Anthropic serving backend ('api' | 'bedrock' | 'vertex') ==
    # 'api' (default): api.anthropic.com with the key above. bedrock/vertex use
    # the SDK's cloud clients and the cloud's own credential chain (AWS SigV4 /
    # Google ADC), no Anthropic key. Beta flags / extra headers: _llm_ext.
    anthropic_backend: Literal["api", "bedrock", "vertex"] = Field(
        default="api",
        validation_alias=AliasChoices("LLM_ANTHROPIC_BACKEND"),
        description="Anthropic serving backend: api, bedrock, or vertex",
    )
    anthropic_aws_region: str | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_ANTHROPIC_AWS_REGION"),
        description="Bedrock region (falls back to the SDK's AWS_REGION)",
    )
    anthropic_vertex_project: str | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_ANTHROPIC_VERTEX_PROJECT"),
        description="Vertex project id (falls back to GOOGLE_CLOUD_PROJECT)",
    )
    anthropic_vertex_region: str | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_ANTHROPIC_VERTEX_REGION"),
        description="Vertex region (falls back to CLOUD_ML_REGION)",
    )

    openai_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("OPENAI_API_KEY"),
        description="Dedicated OpenAI API key (for policy-routed calls)",
    )

    huggingface_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_HUGGINGFACE_API_KEY", "HF_TOKEN"),
        description="Dedicated HuggingFace API key (for policy-routed calls)",
    )

    gemini_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "LLM_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"
        ),
        description="Dedicated Google Gemini API key (for policy-routed calls)",
    )

    # Controls randomness: 0.0 is deterministic, 1.0+ is creative.
    temperature: float = Field(
        default=0.7, ge=0.0, le=2.0, description="Temperature for generation"
    )

    # Optional cap on completion length.
    max_tokens: int | None = Field(
        default=None, description="Maximum tokens to generate"
    )

    # == Client timeouts ==
    # Longest silence accepted at the SDK/HTTP layer. SDK defaults (600s for
    # Anthropic/OpenAI) let a hung upstream block a caller for ~10 minutes.
    request_timeout: float = Field(
        default=120.0,
        gt=0,
        description="Seconds a provider call may stay silent before it is given "
        "up. It bounds the whole wait for a reply that is not streamed; Anthropic "
        "replies are always read as a stream, so a long answer is not cut off.",
    )

    connect_timeout: float = Field(
        default=5.0,
        gt=0,
        description="TCP connect timeout (seconds) for provider SDK calls",
    )

    # == Native tool-calling / structured outputs ==
    # On by default: the structured path still guards on the provider's
    # ``supports_native_tools`` flag, so providers without a native API keep
    # using the prompt-coercion fallback. Set false to force coercion.
    enable_native_tools: bool = Field(
        default=True,
        description="Use providers' native tool-calling / structured-output APIs "
        "in LLMService.generate() (falls back to prompt coercion when off).",
    )

    # Real token streaming of the agent loop's text (``Agent.run_events``).
    stream_agent_text: bool = Field(
        default=True,
        description="Stream an agent turn's text chunk by chunk when the "
        "serving provider supports streamed tool calls "
        "(``supports_streaming_tools``); false restores one TextDelta per "
        "model turn. Env: LLM_STREAM_AGENT_TEXT via the LLM_ prefix.",
    )

    vllm_live_stream_models: str = Field(
        default="",
        description="Regex of vLLM served-model names known not to reason "
        "inline, whose agent text may stream from the first chunk. Other "
        "models hold their answer until a closing think tag so reasoning "
        "never leaks. Env: LLM_VLLM_LIVE_STREAM_MODELS via the LLM_ prefix.",
    )

    # Per-process cap on simultaneously in-flight provider calls: token
    # budgets and rate limits bound spend per request/minute, not how many
    # provider calls a burst of requests opens at once.
    max_concurrent_requests: int = Field(
        default=0,
        ge=0,
        description="Max concurrent LLM provider calls per process, agent turns "
        "and open streams included (0 = unlimited). Env: "
        "LLM_MAX_CONCURRENT_REQUESTS via the LLM_ prefix.",
    )

    # == Cross-provider fallback chain ==
    # Ordered "provider:model" pairs tried when the primary provider fails or
    # its circuit breaker is open. Budget/deadline errors never fall through.
    # Each entry needs its provider's dedicated credentials configured.
    fallback_chain: str = Field(
        default="",
        description="Comma-separated ordered 'provider:model' fallback entries "
        "(e.g. 'openai:gpt-4o-mini,ollama:llama3.2'). Empty disables fallback.",
    )

    # Per-stage latency bound for the chain above. Without one, every stage may
    # spend the full ``request_timeout``, so a chain ending at a slow local
    # model can hold one HTTP request open for minutes — long past the point a
    # reverse proxy (60s by default in nginx) has given up. With it, a stage
    # that overruns becomes a failed attempt and the chain moves on.
    fallback_stage_timeout: float | None = Field(
        default=None,
        gt=0,
        description="Per-stage timeout (seconds) for the fallback chain; "
        "unset means each stage may use the full request timeout.",
    )

    # Bounds the *whole* chain, which nothing else does when no per-stage
    # timeout is set: each stage may spend ``request_timeout`` across
    # ``retry_max_attempts`` plus backoff, so three stages run for many
    # minutes. Unset means ``request_timeout`` — a chain has no business
    # outliving its request. Stages that no longer fit are skipped.
    fallback_total_timeout: float | None = Field(
        default=None,
        gt=0,
        description="Wall-clock timeout (seconds) for the whole fallback "
        "chain; unset falls back to request_timeout.",
    )

    # == Startup posture validation (baselith.core.services.llm.preflight) ==
    preflight: Literal["auto", "off", "warn", "strict"] = Field(
        default="auto",
        description=(
            "Startup LLM posture check: 'auto' (default) fails startup in a "
            "production environment and warns elsewhere, 'warn' always logs, "
            "'strict' always fails, 'off' skips. Never calls a hosted provider."
        ),
    )

    # == Cost-aware model routing ==
    # When enabled, callers may pass task_category to generate_response();
    # the router picks a model tier for that category. Explicit per-call
    # model= and policy-pinned models always win over routing.
    routing_enabled: bool = Field(
        default=False,
        description="Enable cost-aware model routing by task category.",
    )

    routing_policy: str = Field(
        default="",
        description="JSON object mapping task category to model id "
        '(e.g. \'{"planning": "gpt-4o", "classification": "gpt-4o-mini"}\'). '
        "Empty uses the built-in default policy.",
    )

    routing_max_cost_per_1k_usd: float | None = Field(
        default=None,
        gt=0,
        description="Budget cap for routed calls: when the routed model's "
        "approximate cost per 1K tokens exceeds it, the priciest model in the "
        "policy pool that fits is used instead (cheapest if none fits). Empty "
        "disables the cap.",
    )

    # == Extended thinking by task category ==
    # When enabled, calls that carry a task_category (and no explicit
    # effort/thinking_budget) get the default effort tier for that category
    # (baselith.core.services.llm.thinking.DEFAULT_EFFORT_BY_TASK_CATEGORY): hard
    # planning/reasoning gets a reasoning scratchpad, high-volume
    # classification stays off. Only providers with a thinking API honour it
    # (currently Anthropic); others ignore the hint.
    thinking_enabled: bool = Field(
        default=False,
        description="Derive an extended-thinking effort tier from task_category "
        "for providers that support it (off keeps previous behaviour).",
    )

    openai_reasoning_effort: str | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_OPENAI_REASONING_EFFORT"),
        description=(
            "Default reasoning_effort for every OpenAI request (none, low, "
            "medium, high); empty sends nothing. Skipped for gpt-3/gpt-4 models."
        ),
    )

    # == Response Caching ==
    # Exact-match, in-process response cache. The semantic (similarity) tier
    # is separate: SEMANTIC_CACHE_ENABLED (baselith.core.config.cache).
    enable_cache: bool = Field(
        default=True,
        description=(
            "Enable the exact-match in-process LLM response cache "
            "(the semantic tier is SEMANTIC_CACHE_ENABLED)"
        ),
    )

    cache_ttl: int = Field(
        default=3600, description="Cache TTL in seconds (default 1 hour)"
    )

    cache_max_size: int = Field(
        default=1000, description="Maximum number of cached items"
    )

    # == HuggingFace specific settings ==
    # Use the local `transformers` library instead of remote API calls.
    huggingface_local: bool = Field(
        default=False,
        description="Use local transformers instead of HuggingFace Inference API",
    )

    huggingface_device: str = Field(
        default="auto",
        description="Device for local HuggingFace models (auto, cpu, cuda, mps)",
    )

    huggingface_dtype: str = Field(
        default="auto",
        description="Torch dtype for local models (auto, float16, bfloat16, float32)",
    )

    huggingface_trust_remote_code: bool = Field(
        default=False,
        description="Trust remote code when loading HuggingFace models",
    )

    @field_validator("provider")
    @classmethod
    def validate_provider(cls, v: str) -> str:
        """Ensure the requested provider is supported by the framework."""
        if v not in ["openai", "ollama", "huggingface", "anthropic", "gemini", "vllm"]:
            raise ValueError(f"Unsupported provider: {v}")
        return v

    @field_validator(
        "max_tokens",
        "fallback_stage_timeout",
        "api_key",
        "api_base",
        "ollama_api_base",
        "anthropic_api_key",
        "openai_api_key",
        "huggingface_api_key",
        "gemini_api_key",
        "vllm_api_base",
        "vllm_endpoints",
        "vllm_api_key",
        mode="before",
    )
    @classmethod
    def validate_empty_to_none(cls, v: Any) -> Any:
        """Treat a blank environment value as *unset* rather than an empty value.

        A ``.env`` line left as ``ANTHROPIC_API_KEY=`` (or one carrying only
        stray whitespace) must not read as a present credential: admin surfaces
        would advertise the provider as configured and the pin would only fail
        at the first provider call.
        """
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @model_validator(mode="after")
    def warn_trust_remote_code(self) -> "LLMConfig":
        if self.huggingface_trust_remote_code:
            logger.warning(
                "SECURITY: huggingface_trust_remote_code=True — "
                "this allows arbitrary code execution from remote HuggingFace model repositories."
            )
        return self


# VectorStoreConfig and ChatConfig moved to their own modules (module size
# cap); re-exported here so existing imports keep working.
from baselith.core.config.chat import ChatConfig, get_chat_config  # noqa: E402
from baselith.core.config.vectorstore import (  # noqa: E402
    VectorStoreConfig,
    get_vectorstore_config,
    get_vectorstore_config_no_lazy,
)

# --- Service Configuration Singletons ---
# These are the primary entry points for accessing settings across the core.

_llm_config: LLMConfig | None = None


@overridable(LLMConfig)
def get_llm_config() -> LLMConfig:
    """Retrieve or initialize the global LLMConfig singleton."""
    global _llm_config
    if _llm_config is None:
        _llm_config = LLMConfig()
        logger.info(
            f"Initialized LLMConfig with provider={_llm_config.provider}, model={_llm_config.model}"
        )
    return _llm_config


__all__ = [
    "ChatConfig",
    "FineTuningConfig",
    "LLMConfig",
    "VectorStoreConfig",
    "VisionConfig",
    "VoiceConfig",
    "get_chat_config",
    "get_finetuning_config",
    "get_llm_config",
    "get_vectorstore_config",
    "get_vectorstore_config_no_lazy",
    "get_vision_config",
    "get_voice_config",
]
