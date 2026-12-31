"""Backend-specific request settings split out of ``services.py``.

Kept apart so ``services.py`` stays under the size cap. Each class here is
folded into :class:`~baselith.core.config.services.LLMConfig` through
:class:`LLMExtensionSettings`: its fields are LLMConfig fields, read from the
environment like the ones declared in ``services.py``; the generated reference
lists them under this module's own section.

* :class:`VLLMThinkingSettings` - whether a thinking model served by vLLM
  reasons before it answers.
* :class:`AnthropicRequestSettings` - beta flags and extra headers for every
  Anthropic request. Both default to *empty*, which is exactly today's
  behaviour: the stable Messages endpoint, no beta header, no extra header.
* :class:`OpenAIApiSettings` - which OpenAI wire API the ``openai`` provider
  speaks. ``chat`` (Chat Completions) is the default and today's behaviour.
* :class:`LLMExtensionSettings` - the three above as the one base
  ``LLMConfig`` inherits from.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import NoDecode

from baselith.core.config._aliased import AliasedSettings
from baselith.core.config._collections import csv_list

__all__ = [
    "AnthropicRequestSettings",
    "LLMExtensionSettings",
    "OpenAIApiSettings",
    "VLLMThinkingSettings",
]


class VLLMThinkingSettings(AliasedSettings):
    """Whether a thinking model served by vLLM reasons before it answers."""

    vllm_enable_thinking: bool | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_VLLM_ENABLE_THINKING"),
        description=(
            "Whether a thinking model served by vLLM (Qwen3) reasons before it "
            "answers, sent as chat_template_kwargs.enable_thinking on every "
            "request. false is faster and cheaper; true forces it on. Unset "
            "leaves the server's own default. A call that sets enable_thinking "
            "itself keeps its choice."
        ),
    )


class AnthropicRequestSettings(AliasedSettings):
    """Beta flags and extra headers for every Anthropic request."""

    # NoDecode + csv_list: pydantic-settings would otherwise JSON-decode a
    # ``list`` field's raw value, so ``LLM_ANTHROPIC_BETAS=a,b`` (and a blank
    # value) would fail the whole LLMConfig, not just this field.
    #
    # The alias is a full variable name written out: this class declares no
    # ``env_prefix`` of its own (``LLMConfig`` supplies ``LLM_``), and a bare
    # string alias is what lets the env-parsing invariants and the generated
    # reference read the name from the field itself.
    anthropic_betas: Annotated[list[str], NoDecode] = Field(
        default=[],
        validation_alias="LLM_ANTHROPIC_BETAS",
        description=(
            "Anthropic beta feature flags sent on every request (comma-separated "
            "or a JSON array, e.g. 'files-api-2025-04-14,context-1m-2025-08-07'). "
            "When set, requests go through the SDK's beta Messages endpoint with "
            "these flags in the anthropic-beta header; empty (the default) keeps "
            "the stable endpoint and sends no beta header. Per-call betas are "
            "merged on top. Anthropic provider only."
        ),
    )

    anthropic_extra_headers: SecretStr | None = Field(
        default=None,
        validation_alias="LLM_ANTHROPIC_EXTRA_HEADERS",
        description=(
            "Extra HTTP headers added to every Anthropic request, as a JSON "
            'object of string values (e.g. \'{"X-Gateway-Route": "team-a"}\'): '
            "gateway routing, cost attribution. Held as a secret because values "
            "may be gateway credentials; never logged. Empty (the default) adds "
            "none. Anthropic provider only."
        ),
    )

    @field_validator("anthropic_betas", mode="before")
    @classmethod
    def _parse_betas(cls, value: Any) -> Any:
        """Accept a comma-separated string, a JSON array or a blank value."""
        return csv_list(value)


class OpenAIApiSettings(AliasedSettings):
    """Which OpenAI wire API the ``openai`` provider speaks."""

    openai_api: Literal["chat", "responses"] = Field(
        default="chat",
        validation_alias="LLM_OPENAI_API",
        description=(
            "Wire API the openai provider uses: 'chat' (Chat Completions, the "
            "default and the long-standing behaviour) or 'responses' (the "
            "Responses API: stateless calls with store=false, reasoning items "
            "replayed verbatim, the per-call effort hint mapped to "
            "reasoning.effort). A fallback stage 'openai:<model>' follows the "
            "same setting. A custom LLM_API_BASE must serve /v1/responses. "
            "Agent turns are not streamed in 'responses' mode. openai provider "
            "only."
        ),
    )

    @field_validator("openai_api", mode="before")
    @classmethod
    def _normalise_openai_api(cls, value: Any) -> Any:
        """Accept any letter case and stray whitespace around the name."""
        return value.strip().lower() if isinstance(value, str) else value


class LLMExtensionSettings(
    VLLMThinkingSettings, AnthropicRequestSettings, OpenAIApiSettings
):
    """Every backend-specific request setting :class:`LLMConfig` inherits.

    One combined base keeps ``services.py`` (at the module size cap) from
    growing a base-class list each time a backend gains a setting.
    """
