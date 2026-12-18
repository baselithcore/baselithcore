"""Where a call to a model can go, and whether an institution's records policy lets it.

A plugin that sends a person's records to a model (a student's question, a transcript)
needs two answers: *where can this call actually end up*, and *has the institution that
owns the records approved that*. Both belong to the platform, not to each plugin, so that
every plugin judges "local" the same way and no two can disagree about an endpoint.

**The hops.** A call leaves on one *path*: the model a scope is pinned to, each provider
its fallback chain hands the call to when that one fails, and (for a plugin that ranks
text first) the embedding service. Whether the path is local is a fact about **every hop**,
not the first: a provider *named* ``vllm`` may be configured to a hosted endpoint, and a
local model may fall back to a hosted one. :func:`model_hops` resolves each hop's endpoint
with the funnel's own resolvers (``api_base_for``, ``vllm_endpoints``), because judging by a
second reading of the same settings is how a hosted server ends up counted as local.

**The rule.** :func:`check_egress` applies the policy the institution assigned the plugin
(see :mod:`baselith.core.compliance.records_policy`): a hop on the operator's own
infrastructure is always allowed; any other hop must be one of the policy's approved
destinations, by provider and, when the approval names one, by host. The approval is the
institution's own determination (a contract, a school-official designation); this module
records nothing about it and judges nothing about it. Failing closed, in three answers:

* no policy applies (no resolver, or nothing assigned): nothing is checked;
* a policy applies: every non-local hop has to be approved, or the call is refused;
* the policy cannot be read and none was ever known: the call is refused. A policy that
  *was* known is used while the resolver is down (the seam hands it back marked stale).
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Literal
from urllib.parse import urlparse

from baselith.core.compliance.records_policy import (
    RecordsPolicy,
    resolve_records_policy,
)

__all__ = [
    "EgressRefused",
    "Hop",
    "HopKind",
    "HopState",
    "chain_providers",
    "check_egress",
    "embedding_hop",
    "hop_state",
    "internal_host",
    "model_hops",
    "provider_name",
]

HopKind = Literal["model", "fallback", "embeddings"]
HopState = Literal["local", "approved", "not_approved"]


@dataclass(frozen=True)
class Hop:
    """One place a call can reach.

    Attributes:
        kind: ``model`` (the pinned model), ``fallback`` (a provider the chain may hand
            the call to) or ``embeddings`` (the service that embeds the text).
        provider: The provider's name, lower case; ``unknown`` when the configuration
            names none.
        host: The host the endpoint names, or ``None`` when the configuration names no
            endpoint (a hosted provider's own API).
        local: Whether it is on this machine or the operator's own network.
    """

    kind: HopKind
    provider: str
    host: str | None
    local: bool


class EgressRefused(Exception):
    """A call may not go where it would go.

    Attributes:
        code: ``records_policy_unavailable`` (a policy may apply and cannot be read) or
            ``provider_not_approved`` (a hop is not an approved destination).
        provider: The provider of the first hop that is not approved, if that was the
            reason.
    """

    def __init__(
        self,
        code: Literal["records_policy_unavailable", "provider_not_approved"],
        provider: str | None = None,
    ) -> None:
        super().__init__(code if provider is None else f"{code}: {provider}")
        self.code = code
        self.provider = provider


#: The networks that count as the operator's own: loopback, the private ranges (RFC 1918),
#: link-local, unique-local IPv6 and "this host". An explicit list, not ``is_private``, which
#: also admits documentation, benchmarking and reserved ranges that are nobody's network.
_INTERNAL_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "0.0.0.0/32",
        "::1/128",
        "::/128",
        "fc00::/7",
        "fe80::/10",
    )
)
_INTERNAL_SUFFIXES = (".svc", ".cluster.local", ".local")
#: A label the resolver may read as a number: ``2130706433``, ``0x7f``, ``017700000001``.
_NUMERIC_LABEL = re.compile(r"0x[0-9a-f]+|[0-9]+")


def _address(name: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """``name`` as an IP address, or ``None``; an IPv4-mapped IPv6 address is the IPv4 one."""
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def internal_host(host: str | None) -> bool:
    """Whether a host is on this machine or inside the operator's own network.

    An IP address is judged by the address alone, against the explicit list of the
    operator's networks. A name that is not an address counts when it is ``localhost``, a
    single label (a service name on a cluster or a LAN) or ends in a usual internal suffix;
    a public name does not, and neither does a host that cannot be read.

    Two spellings are never taken for a name: an address the resolver would read in a form
    this function does not (``2130706433``, ``0x7f.1``, ``0177.0.0.1`` are IPv4 addresses to
    ``inet_aton``, and a malformed IPv6 literal) is **not** internal, because a single-label
    rule would otherwise wave through ``134744072`` (8.8.8.8) and ``2606:4700::1111``.
    """
    if not host:
        return False
    name = host.strip().lower().rstrip(".")
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    if not name:
        return False
    address = _address(name)
    if address is not None:
        return any(
            address in network
            for network in _INTERNAL_NETWORKS
            if network.version == address.version
        )
    if ":" in name or all(_NUMERIC_LABEL.fullmatch(label) for label in name.split(".")):
        return False
    return name == "localhost" or "." not in name or name.endswith(_INTERNAL_SUFFIXES)


def provider_name(service: Any) -> str:
    """The provider a service talks to, lower case."""
    return str(getattr(getattr(service, "config", None), "provider", "") or "").lower()


def chain_providers(chain: str | None) -> list[str]:
    """The providers a fallback chain (``provider:model,provider:model``) may reach."""
    return [
        part.split(":", 1)[0].strip().lower()
        for part in (chain or "").split(",")
        if part.strip()
    ]


class _Lenient:
    """A configuration whose missing settings read as unset, whatever object it is."""

    def __init__(self, config: Any) -> None:
        self._config = config

    def __getattr__(self, name: str) -> Any:
        return getattr(self._config, name, None)


def _endpoints(config: Any, provider: str) -> list[str]:
    """Every endpoint the funnel would dial for ``provider``, resolved as the funnel does."""
    from baselith.core.services.llm._fallback_support import stage_endpoints

    lenient: Any = _Lenient(config)  # duck-types the LLMConfig the resolvers read
    return list(stage_endpoints(lenient, provider))


def _host(endpoint: str) -> str | None:
    """The host of an endpoint written with or without a scheme (``box:11434``)."""
    text = endpoint.strip()
    return urlparse(text if "://" in text else f"http://{text}").hostname


#: Providers that, with no endpoint configured, talk to this machine (or run in this process).
#: Any other provider's SDK default is its vendor's host, whatever the operator's list says.
_LOCAL_BY_DEFAULT = frozenset({"ollama", "vllm", "huggingface_local", "local"})


def _hops(
    kind: Literal["model", "fallback"],
    provider: str,
    endpoints: list[str],
    allowed: set[str],
) -> list[Hop]:
    """One hop per endpoint; a host that cannot be read is not local.

    With no endpoint the provider's SDK default applies, which is this machine only for the
    providers in ``_LOCAL_BY_DEFAULT``: a provider the operator allow-listed (a gateway of
    their own, say) without naming where it is cannot be shown to be on their network.
    """
    if not endpoints:
        local = provider in allowed and provider in _LOCAL_BY_DEFAULT
        return [Hop(kind, provider, None, local)]
    hops = []
    for endpoint in endpoints:
        host = _host(endpoint)
        local = bool(provider) and provider in allowed and internal_host(host)
        hops.append(Hop(kind, provider, host, local))
    return hops


def _stage_config(config: Any, overrides: dict[str, Any]) -> Any:
    """``config`` with a stage's overrides applied, the way the funnel's clone is made."""
    copier = getattr(config, "model_copy", None)
    if callable(copier):
        return copier(update=overrides)
    return SimpleNamespace(
        **{**vars(config), **overrides}
    )  # a duck-typed configuration


def _fallback_hops(service: Any, provider: str, allowed: set[str]) -> list[Hop]:
    """The hops of one fallback stage, on the configuration the funnel builds that stage from.

    The funnel does not build a stage from the primary's configuration: for a provider whose
    credential the primary lacks it reads the deployment's own (``_credential_source``), and
    the endpoint follows (``_stage_overrides``). Both are the funnel's own functions, applied
    to the same base, so this list cannot disagree with the call, and the funnel keys its
    cached stage by the endpoints it dials, so no other base's stage is served instead. A
    stage whose endpoint cannot be worked out is not local.
    """
    try:
        from baselith.core.services.llm._fallback_support import (
            _credential_source,
            _stage_overrides,
        )

        config = getattr(service, "config", None)
        base: Any = SimpleNamespace(config=_Lenient(config))
        source = _credential_source(base, provider)
        stage = _stage_config(config, _stage_overrides(source, provider))
        endpoints = _endpoints(stage, provider)
    except Exception:  # the stage cannot be resolved: fail closed
        return [Hop("fallback", provider, None, False)]
    return _hops("fallback", provider, endpoints, allowed)


def model_hops(service: Any, local_providers: Collection[str]) -> list[Hop]:
    """Every hop a call on ``service`` can take: the model, then each fallback.

    Args:
        service: The model service (anything with a ``config``).
        local_providers: The providers counted as local; an endpoint still has to be on
            the operator's network for the provider to count.
    """
    allowed = {name.lower() for name in local_providers}
    config = getattr(service, "config", None)
    provider = provider_name(service)
    if provider == "huggingface" and getattr(config, "huggingface_local", False):
        provider = "huggingface_local"  # the core's local mode of that provider
    hops = (
        _hops("model", provider, _endpoints(config, provider), allowed)
        if provider
        else [Hop("model", "unknown", None, False)]
    )
    for name in chain_providers(getattr(config, "fallback_chain", "")):
        hops.extend(_fallback_hops(service, name, allowed))
    return hops


def embedding_hop() -> Hop | None:
    """Where a text goes to be embedded, or ``None`` when no service is configured.

    A model loaded in this process (``backend=local``) is local. A remote one is the
    server the configuration names, local when that is on this machine or the operator's
    network. An unreadable configuration is reported as a hop that is not known to be
    local, never as no hop: a caller must not mistake "could not tell" for "nowhere".
    """
    try:
        from baselith.core.config.inference import get_embedding_config

        config = get_embedding_config()
        if config.backend == "local":
            return Hop("embeddings", "local", None, True)
        if not config.url:
            return None
        host = _host(str(config.url))
        return Hop("embeddings", "tei", host, internal_host(host))
    except Exception:  # an unreadable config is "not known to be local"
        return Hop("embeddings", "tei", None, False)


def hop_state(policy: RecordsPolicy | None, hop: Hop) -> HopState:
    """How one hop stands under a policy: ``local``, ``approved`` or ``not_approved``."""
    if hop.local:
        return "local"
    if policy is not None and policy.approves(hop.provider, hop.host):
        return "approved"
    return "not_approved"


async def check_egress(
    hops: Sequence[Hop], *, regime: str, plugin: str, tenant: str
) -> None:
    """Refuse a call that would reach a destination the institution has not approved.

    Args:
        hops: Everything the call can reach (see :func:`model_hops`).
        regime: The records regime (``ferpa``).
        plugin: The plugin asking: a policy is assigned to a plugin, not to a deployment.
        tenant: The institution the records belong to: the one the platform resolved the
            caller to, never one named by a request.

    Raises:
        EgressRefused: ``records_policy_unavailable`` when a policy may apply and cannot
            be read, or ``provider_not_approved`` naming the first hop that is not.
    """
    resolution = await resolve_records_policy(regime, plugin, tenant)
    if not resolution.enforced:
        return
    policy = resolution.policy
    if policy is None:  # unavailable: the register is down and nothing is known
        raise EgressRefused("records_policy_unavailable")
    for hop in hops:
        if hop_state(policy, hop) == "not_approved":
            raise EgressRefused("provider_not_approved", hop.provider)
