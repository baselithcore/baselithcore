"""Central per-plugin LLM policy seam.

An operator may pin, per plugin, which LLM provider (and model) the shared LLM
funnel should use — e.g. route a coding plugin to Anthropic while the rest of
the deployment stays on the config default. The policy *source* is
domain-specific (it lives in an admin plugin's store), so core only exposes a
registration seam and never imports the plugin — the same Sacred-Core pattern
as ``baselith.core.context.set_plugin_tenancy_resolver``.

Resolution is identity-derived and safe by construction:

* The *calling plugin* comes from :func:`baselith.core.context.get_current_plugin`,
  bound only at framework chokepoints (plugin-context middleware, orchestrator
  dispatch) — never self-declared by the plugin.
* The resolver must be cheap and total (cached, never raising); any failure or
  invalid value degrades to "no policy", i.e. the deployment-default provider,
  unless the last answer it gave for that plugin was a strict pin.
* Credentials are **not** part of a policy. A policy names a provider/model;
  the provider's key always comes from central configuration
  (:class:`baselith.core.config.services.LLMConfig`), so secrets never live in the
  policy store.

When no resolver is registered behaviour is identical to a deployment without
policies: every caller gets the config-default service.
"""

from __future__ import annotations

import contextvars
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

#: Providers the shared LLM funnel can construct (mirrors ``LLMConfig.provider``).
SUPPORTED_PROVIDERS: tuple[str, ...] = (
    "openai",
    "ollama",
    "huggingface",
    "anthropic",
    "gemini",
    "vllm",
)


@dataclass(frozen=True)
class PluginLLMPolicy:
    """An operator-pinned LLM routing decision for one plugin.

    Attributes:
        provider: Provider to route the plugin's LLM calls to, or ``None`` to
            keep the deployment default. Must be one of
            :data:`SUPPORTED_PROVIDERS` (invalid values are dropped at
            resolution time).
        model: Model id to pin. When set it wins over the plugin's own
            per-call ``model=`` overrides — a pin is governance, not a hint.
            ``None`` keeps the provider's configured default model.
        strict: Refuse the call when the pin cannot be served, instead of using
            the deployment default, and never fail over to another provider.
            For a pin that says where data may go. Off by default: a pin is
            normally a preference that must not cost availability.
    """

    provider: str | None = None
    model: str | None = None
    strict: bool = False

    def is_empty(self) -> bool:
        """True when the policy pins nothing (equivalent to no policy)."""
        return not (self.provider or self.model)


# A resolver is called ``resolver(plugin_name, scope)`` where ``scope`` is an
# optional named sub-policy (see ``PluginMetadata.llm_scopes``) or ``None`` for
# the plugin default. Resolvers registered with the older single-argument
# signature are still supported (see ``_call_resolver``).
_PluginLLMPolicyResolver = Callable[[str, "str | None"], "PluginLLMPolicy | None"]
_plugin_llm_policy_resolver: _PluginLLMPolicyResolver | None = None

#: The strict pins the resolver last answered, by plugin and scope: what is left
#: to go by when it raises. Of this process only, and only once it has answered;
#: before that a strict pin cannot be told from no pin.
_strict_pins: dict[tuple[str, str | None], PluginLLMPolicy] = {}


def set_plugin_llm_policy_resolver(
    resolver: _PluginLLMPolicyResolver | None,
) -> None:
    """Register (or clear, with ``None``) the per-plugin LLM policy source.

    An admin plugin installs this at activation. ``resolver(plugin_name,
    scope)`` returns the :class:`PluginLLMPolicy` pinned for that plugin (and
    named sub-scope, or the default when ``scope`` is ``None``), or ``None`` to
    use the deployment default. It must be cheap and total (cached, never
    raising) — it is consulted on every LLM service resolution. A resolver with
    the legacy single-argument signature ``resolver(plugin_name)`` is still
    accepted (it is called without the scope and so pins every scope alike).
    """
    global _plugin_llm_policy_resolver
    _plugin_llm_policy_resolver = resolver
    if resolver is None:
        _strict_pins.clear()


def _call_resolver(
    resolver: _PluginLLMPolicyResolver, plugin_name: str, scope: str | None
) -> PluginLLMPolicy | None:
    """Invoke the resolver, tolerating the legacy single-arg signature.

    A resolver error degrades to ``None`` (deployment default): a glitch there
    must not take down plugins nobody restricted.

    Raises:
        PinnedProviderUnavailableError: It failed, and its last answer for this
            plugin was a strict pin. Where the data may go now is not known.
    """
    try:
        try:
            policy = resolver(plugin_name, scope)
        except TypeError:
            # Back-compat: a resolver registered with the old ``(plugin_name,)``
            # signature — call it without the scope (it pins every scope alike).
            policy = resolver(plugin_name)  # type: ignore[call-arg]
    except Exception as exc:
        strict = _strict_pins.get((plugin_name, scope))
        logger.error(
            "llm_policy_resolver_failed",
            extra={"plugin": plugin_name, "refused": strict is not None},
            exc_info=True,
        )
        if strict is None:
            return None
        from baselith.core.services.llm.exceptions import (
            PinnedProviderUnavailableError,
        )

        raise PinnedProviderUnavailableError(
            "This plugin has a strict LLM provider pin and its policy cannot be read"
        ) from exc
    if policy is not None and policy.strict and not policy.is_empty():
        _strict_pins[(plugin_name, scope)] = policy
    else:
        _strict_pins.pop((plugin_name, scope), None)
    return policy


def _validate(
    policy: PluginLLMPolicy | None, plugin_name: str
) -> PluginLLMPolicy | None:
    """Drop empty policies and those naming an unsupported provider.

    A strict one is kept whatever it names: dropped, it would read as "not
    pinned" and the call would go to the default provider.
    """
    if policy is None or policy.is_empty():
        return None
    if policy.strict:
        return policy
    if policy.provider is not None and policy.provider not in SUPPORTED_PROVIDERS:
        logger.warning(
            "Ignoring LLM policy for plugin %r: unsupported provider %r",
            plugin_name,
            policy.provider,
        )
        return None
    return policy


def resolve_plugin_llm_policy(
    plugin_name: str, scope: str | None = None
) -> PluginLLMPolicy | None:
    """The LLM policy pinned for *plugin_name* (and *scope*), or ``None``.

    When *scope* names a declared LLM sub-policy (e.g. ``"ingestion"``) that has
    no pin of its own, resolution **falls back to the plugin's default pin**
    (``scope=None``); only then to the deployment default. Degrades to ``None``
    whenever no resolver is registered, the resolver raises, or the policy is
    empty/invalid — a policy-store outage or a bad row can never break LLM
    availability, except for a plugin last known to be pinned strictly. A policy
    naming an unsupported provider is dropped entirely (its ``model`` alone could
    belong to that provider).

    Raises:
        PinnedProviderUnavailableError: See :func:`_call_resolver`.
    """
    resolver = _plugin_llm_policy_resolver
    if resolver is None:
        return None
    policy = _validate(_call_resolver(resolver, plugin_name, scope), plugin_name)
    if policy is None and scope is not None:
        policy = _validate(_call_resolver(resolver, plugin_name, None), plugin_name)
    return policy


# --------------------------------------------------------------------------- #
# Carrying a policy where no resolver exists (background jobs)
# --------------------------------------------------------------------------- #
#
# The resolver is installed by an admin plugin at activation, which happens in
# the API process. Most queue jobs start no plugin, so `resolve_active_llm_policy`
# there answers "no policy" — a plugin's pinned provider applied to its
# HTTP calls while its background work silently kept using the deployment
# default. Same plugin, two different models, and nothing on screen to say so.
#
# The fix is to carry the decision with the work: whoever enqueues (in the API,
# where the resolver lives) records the resolved policy on the job, and the
# worker binds it for the duration of that job. A live resolver always wins —
# this is a fallback, not a cache.

_bound_policy: contextvars.ContextVar[PluginLLMPolicy | None] = contextvars.ContextVar(
    "bound_llm_policy", default=None
)


def bind_llm_policy(policy: PluginLLMPolicy | None) -> contextvars.Token:
    """Bind *policy* for this execution context; returns a reset token."""
    return _bound_policy.set(policy)


def reset_llm_policy(token: contextvars.Token) -> None:
    """Undo a :func:`bind_llm_policy`."""
    _bound_policy.reset(token)


def get_bound_llm_policy() -> PluginLLMPolicy | None:
    """The policy explicitly bound to this context, if any."""
    return _bound_policy.get()


def policy_as_meta(policy: PluginLLMPolicy | None) -> dict[str, str] | None:
    """Serialize *policy* for transport on a job's metadata."""
    if policy is None or policy.is_empty():
        return None
    meta: dict[str, str] = {}
    if policy.provider:
        meta["provider"] = policy.provider
    if policy.model:
        meta["model"] = policy.model
    if policy.strict:
        meta["strict"] = "true"
    return meta


def policy_from_meta(meta: Mapping[str, object] | None) -> PluginLLMPolicy | None:
    """Rebuild a policy from job metadata, dropping anything malformed."""
    if not isinstance(meta, Mapping):
        return None
    provider = meta.get("provider")
    model = meta.get("model")
    policy = PluginLLMPolicy(
        provider=provider if isinstance(provider, str) and provider else None,
        model=model if isinstance(model, str) and model else None,
        strict=meta.get("strict") == "true",
    )
    return _validate(policy, "<job>")


def resolve_active_llm_policy() -> PluginLLMPolicy | None:
    """The LLM policy for the plugin bound to the current execution context.

    Combines :func:`baselith.core.context.get_current_plugin` (who is calling) with
    :func:`resolve_plugin_llm_policy` (what is pinned for them). Returns
    ``None`` — i.e. use the deployment default — when no plugin is bound.
    """
    from baselith.core.context import get_current_plugin

    plugin = get_current_plugin()
    if not plugin:
        return None
    return resolve_plugin_llm_policy(plugin)


def job_llm_policy() -> PluginLLMPolicy | None:
    """The policy a job queued from this context has to carry.

    With the resolver down it is the strict pin last known for the plugin: a job
    that carried none would run on the default provider.
    """
    from baselith.core.context import get_current_plugin
    from baselith.core.services.llm.exceptions import PinnedProviderUnavailableError

    try:
        policy = resolve_active_llm_policy()
    except PinnedProviderUnavailableError:
        policy = _strict_pins.get((get_current_plugin() or "", None))
    return policy or get_bound_llm_policy()


__all__ = [
    "SUPPORTED_PROVIDERS",
    "PluginLLMPolicy",
    "bind_llm_policy",
    "get_bound_llm_policy",
    "job_llm_policy",
    "policy_as_meta",
    "policy_from_meta",
    "reset_llm_policy",
    "resolve_active_llm_policy",
    "resolve_plugin_llm_policy",
    "set_plugin_llm_policy_resolver",
]
