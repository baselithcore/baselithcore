"""Process-wide LLM service resolution — default singleton + policy clones.

``get_llm_service()`` is the shared funnel every framework consumer calls. It
returns the config-default singleton, unless the current execution context is
bound to a plugin (see :func:`baselith.core.context.get_current_plugin`) whose LLM
routing an operator has pinned via the central per-plugin policy seam
(:mod:`baselith.core.services.llm.policy`). In that case it returns a cached
:class:`~baselith.core.services.llm.service.LLMService` built for the pinned
provider/model — cloned from the central config, so credentials, timeouts,
caching and cost accounting all stay identical to the default service.

Fail-open by design: an unusable policy (unsupported provider, missing
credentials, provider pinned without a model on a cross-provider switch) is
logged and the default service is served instead — central governance must
never break LLM availability. The exception is a policy marked ``strict``: it
says where data may go, so a call it cannot serve is refused.
"""

from __future__ import annotations

import importlib.util
import os
import threading
from typing import TYPE_CHECKING

from baselith.core.config import get_llm_config
from baselith.core.observability.logging import get_logger
from baselith.core.services.llm._late_binding import mark_funnel_issued
from baselith.core.services.llm.credentials import resolve_llm_credential
from baselith.core.services.llm.exceptions import PinnedProviderUnavailableError
from baselith.core.services.llm.policy import (
    SUPPORTED_PROVIDERS,
    PluginLLMPolicy,
    get_bound_llm_policy,
    resolve_active_llm_policy,
)

if TYPE_CHECKING:
    from pydantic import SecretStr

    from baselith.core.config.services import LLMConfig
    from baselith.core.services.llm.service import LLMService

logger = get_logger(__name__)

# Default singleton + per-(provider, model) policy clones. The clone cache is
# keyed by the *effective* pair (and by whether the pin is strict, which turns
# failover off) so two plugins pinned to the same target share one provider
# client instead of building N.
_default_service: LLMService | None = None
_policy_services: dict[tuple[str, str, bool], LLMService] = {}
_lock = threading.Lock()


def _nonblank(secret: SecretStr | None) -> SecretStr | None:
    """*secret* when it carries an actual value, ``None`` when blank.

    A credential set to an empty/whitespace-only string is not a credential:
    it must read as *absent* everywhere, not as a configured-but-broken key.
    """
    if secret is None or not secret.get_secret_value().strip():
        return None
    return secret


def api_key_from_config(config: LLMConfig, provider: str) -> SecretStr | None:
    """*provider*'s credential **from central configuration only**.

    Deliberately never consults the credential seam, so an admin surface can
    ask "does the deployment already carry this key?" without a stored key
    making the provider look deployment-managed — and without mutating any
    process-wide state to find out.
    """
    dedicated: SecretStr | None = {
        "anthropic": config.anthropic_api_key,
        "openai": config.openai_api_key,
        "huggingface": config.huggingface_api_key,
        "gemini": getattr(config, "gemini_api_key", None),
        "vllm": getattr(config, "vllm_api_key", None),
    }.get(provider)
    if _nonblank(dedicated) is not None:
        return dedicated
    if provider == "vllm":
        # Never the primary key: ``LLM_API_KEY`` also answers to
        # ``LLM_OPENAI_API_KEY``, and a hosted key must not reach a self-hosted
        # server. vLLM authenticates with its own key or none at all.
        return None
    if provider == config.provider:
        return _nonblank(config.api_key)
    return None


def api_key_for(config: LLMConfig, provider: str) -> SecretStr | None:
    """Central credential for *provider*: dedicated key, else the primary one.

    The primary ``LLMConfig.api_key`` belongs to the configured default
    provider, so it is only used when *provider* matches it; other providers
    must supply their dedicated ``<provider>_api_key`` field. When central
    configuration holds nothing, a credential registered through
    :mod:`baselith.core.services.llm.credentials` is consulted last.
    """
    configured = api_key_from_config(config, provider)
    if configured is not None:
        return configured
    # Only here — where central configuration yielded nothing — may a stored
    # credential apply. This makes environment precedence structural.
    return resolve_llm_credential(provider)


def api_base_for(config: LLMConfig, provider: str) -> str | None:
    """*provider*'s endpoint, or ``None`` to let its SDK use its own default.

    A base URL belongs to **one** provider. ``LLMConfig.api_base`` is the
    endpoint of the deployment's *default* provider, so handing it to a
    policy-routed call that switched providers points that call at the wrong
    server: an OpenAI-compatible gateway has no ``/api/chat``, so an Ollama pin
    against it stalls until the read timeout and then reports a timeout — a
    misconfiguration wearing the costume of a slow model.

    Precedence for Ollama, widest-to-narrowest, chosen so no existing
    deployment changes behaviour:

    1. ``LLM_OLLAMA_API_BASE`` — the dedicated field, mirroring how a dedicated
       ``<provider>_api_key`` outranks the primary one.
    2. ``LLM_API_BASE``, but only when Ollama *is* the deployment default —
       the historical meaning of that field.
    3. ``OLLAMA_HOST`` — the SDK's own convention, and often exported
       machine-wide, which is exactly why it ranks last rather than shadowing
       an explicit configuration choice.

    Args:
        config: The central LLM configuration.
        provider: The provider a call is actually routed to.

    Returns:
        The endpoint to use, or ``None`` when the provider has none configured
        (its SDK default applies — for Ollama, ``localhost:11434``).
    """
    if provider == "ollama":
        if config.ollama_api_base:
            return config.ollama_api_base
        if config.provider == "ollama" and config.api_base:
            return config.api_base
        return os.environ.get("OLLAMA_HOST") or None
    if provider == "vllm":
        # The first configured server. With several (LLM_VLLM_ENDPOINTS) a
        # call is routed by model instead — see ``baselith.core.services.llm.
        # vllm_endpoints``; this answers "where is vLLM" for single-URL callers.
        from baselith.core.services.llm.vllm_endpoints import vllm_endpoints

        endpoints = vllm_endpoints(config)
        return endpoints[0] if endpoints else None
    # The shared ``api_base`` is only meaningful for the provider it was
    # configured for; every other provider must fall back to its SDK default.
    if provider == config.provider:
        return config.api_base
    return None


def _gemini_sdk_available() -> bool:
    """Whether the optional ``google-genai`` extra is importable.

    The Gemini provider imports the SDK lazily at first use, so a deployment
    with a key but without ``baselith-core[gemini]`` would build a service that
    only fails on the first call. Admin surfaces must not offer that pin.
    """
    try:
        return importlib.util.find_spec("google.genai") is not None
    except (ImportError, ValueError):  # namespace-package edge cases
        return False


def provider_configured(config: LLMConfig, provider: str) -> bool:
    """Whether *provider* has the central credentials/setup it needs to serve.

    Used by admin surfaces to show which providers a policy may pin. Ollama is
    keyless (local endpoint); HuggingFace works keyless in local mode.
    """
    if provider == "ollama":
        return True
    if provider == "vllm":
        # Keyless is the common case; what a vLLM stage cannot do without is
        # an endpoint, since none is ever guessed.
        return api_base_for(config, provider) is not None
    if provider == "huggingface":
        return config.huggingface_local or api_key_for(config, provider) is not None
    if provider == "gemini" and not _gemini_sdk_available():
        return False
    return api_key_for(config, provider) is not None


def provider_setup_hint(provider: str) -> str:
    """The setting an operator changes to make *provider* usable.

    Most providers lack a key; vLLM lacks an endpoint, and telling its
    operator to "set the API key" sends them after the wrong setting.

    Args:
        provider: The provider a diagnostic found unconfigured.

    Returns:
        str: One sentence naming the setting.
    """
    if provider == "vllm":
        return "Set LLM_VLLM_API_BASE to the vLLM server (http://gpu-host:8000/v1)."
    return f"Set the API key for {provider!r}."


def _get_default_service() -> LLMService:
    """The config-default singleton (created on first use)."""
    global _default_service
    if _default_service is None:
        from baselith.core.services.llm.service import LLMService

        # Funnel-issued: a caller that keeps it still follows the pin of
        # whoever calls through it (see ``_late_binding``).
        _default_service = mark_funnel_issued(LLMService())
    return _default_service


def require_servable(policy: PluginLLMPolicy) -> None:
    """Refuse a strict policy that does not name a target.

    Raises:
        PinnedProviderUnavailableError: An unsupported provider, or another
            provider than the default without a model for it.
    """
    if policy.provider and policy.provider not in SUPPORTED_PROVIDERS:
        raise refused(policy, "this deployment does not support that provider")
    if (
        policy.provider
        and policy.provider != get_llm_config().provider
        and not policy.model
    ):
        raise refused(policy, "it names no model for that provider")


def refused(policy: PluginLLMPolicy, reason: str) -> PinnedProviderUnavailableError:
    """The error of a strict pin that cannot be served."""
    return PinnedProviderUnavailableError(
        f"This plugin is pinned to LLM provider {policy.provider or 'default'!r} "
        f"(strict) and the pin cannot be served: {reason}"
    )


def _service_for_policy(policy: PluginLLMPolicy) -> LLMService | None:
    """A cached service honouring *policy*, or ``None`` to use the default.

    Cross-provider pins require an explicit model (the default model belongs
    to the default provider and would be meaningless — likely a hard error —
    on another one), so a provider-only cross pin is ignored.

    Raises:
        PinnedProviderUnavailableError: The policy is strict and unusable.
    """
    base = get_llm_config()
    provider = policy.provider or base.provider
    model = policy.model or base.model
    if policy.strict:
        require_servable(policy)
    if policy.provider and policy.provider != base.provider and not policy.model:
        logger.warning(
            "LLM policy pins provider %r without a model (default model %r "
            "belongs to %r) — ignoring the policy",
            policy.provider,
            base.model,
            base.provider,
        )
        return None
    key = (provider, model, policy.strict)
    service = _policy_services.get(key)
    if service is not None:
        return service
    with _lock:
        service = _policy_services.get(key)
        if service is not None:
            return service
        from baselith.core.services.llm.service import LLMService

        try:
            config = base.model_copy(
                update={
                    "provider": provider,
                    "model": model,
                    "api_key": api_key_for(base, provider),
                    # Endpoints are per-provider: carrying the default
                    # provider's URL across a switch aims the call at the
                    # wrong server (see ``api_base_for``).
                    "api_base": api_base_for(base, provider),
                    # A fallback stage is another provider.
                    **({"fallback_chain": ""} if policy.strict else {}),
                }
            )
            service = LLMService(config=config)
        except Exception as exc:
            if policy.strict:
                logger.error(
                    "Strict LLM policy target %s/%s unusable: %s", provider, model, exc
                )
                from baselith.core.services.llm.errors import neutral_error_text

                raise refused(policy, neutral_error_text(exc)) from exc
            logger.warning(
                "LLM policy target %s/%s unusable — serving the default "
                "provider instead: %s",
                provider,
                model,
                exc,
            )
            return None
        if policy.model:
            # A pinned model is governance, not a hint: it also wins over the
            # plugin's own per-call ``model=`` overrides.
            service._pinned_model = policy.model
        _policy_services[key] = mark_funnel_issued(service)
        return service


def get_llm_service() -> LLMService:
    """Get the LLM service for the current execution context.

    Returns the config-default singleton, or — when the bound plugin has an
    operator-pinned LLM policy, or a policy was bound explicitly for this
    context (background jobs, see :func:`baselith.core.services.llm.policy.bind_llm_policy`)
    — a cached clone routed to the pinned provider/model. A policy problem
    falls back to the default, unless the policy is strict.

    Returns:
        LLMService: The shared service instance for this context.

    Raises:
        PinnedProviderUnavailableError: The pin is strict and cannot be served.
    """
    # A live resolver wins; the bound policy is the fallback for processes that
    # started no plugin (most queue jobs), where the resolver was never installed
    # and the pin travels on the job instead. See baselith.core.services.llm.policy.
    policy = resolve_active_llm_policy() or get_bound_llm_policy()
    if policy is None:
        return _get_default_service()
    return _service_for_policy(policy) or _get_default_service()


def reset_llm_service() -> None:
    """Clear the default singleton and every policy-derived clone.

    Forces fresh initialization on the next :func:`get_llm_service` call —
    for tests, hot-reloading configuration, or after rotating credentials.
    """
    global _default_service
    with _lock:
        _default_service = None
        _policy_services.clear()


async def close_llm_services() -> None:
    """Close and drop every cached LLM service (application shutdown).

    Covers the default singleton, the per-plugin policy clones and the
    fallback-stage clones, each closed once; a failing close is logged and
    does not stop the others. The next :func:`get_llm_service` builds afresh.
    """
    global _default_service
    from baselith.core.services.llm._fallback_support import take_fallback_services

    with _lock:
        cached = [_default_service, *_policy_services.values()]
        _default_service = None
        _policy_services.clear()
    cached += take_fallback_services()
    seen: set[int] = set()
    for service in cached:
        if service is None or id(service) in seen:
            continue
        seen.add(id(service))
        try:
            await service.close()
        except Exception as exc:
            logger.warning("LLM service close failed: %s", exc)


__all__ = [
    "api_base_for",
    "api_key_for",
    "api_key_from_config",
    "close_llm_services",
    "get_llm_service",
    "provider_configured",
    "provider_setup_hint",
    "reset_llm_service",
]
