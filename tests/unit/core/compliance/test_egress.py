"""One definition of "local", and one rule for where an institution's records may go.

Every plugin that sends a person's records to a model asks the same two questions: where can
this call end up (every hop, resolved as the funnel resolves it), and has the institution
approved that. Both are answered here, so no two plugins can disagree.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.compliance import records_policy as seam
from baselith.core.compliance.egress import (
    EgressRefused,
    Hop,
    chain_providers,
    check_egress,
    embedding_hop,
    hop_state,
    internal_host,
    model_hops,
)
from baselith.core.compliance.records_policy import (
    EgressDestination,
    RecordsPolicy,
    register_records_policy_resolver,
    reset_records_policy,
)

pytestmark = [pytest.mark.unit]

LOCAL = ("ollama", "vllm", "huggingface_local", "local")
AT = datetime(2026, 12, 15, tzinfo=UTC)
INSTITUTION, OTHER = "uni-a", "uni-b"


def approval(provider: str, host: str = "") -> EgressDestination:
    return EgressDestination(
        provider=provider,
        host=host,
        approved_by="records-officer",
        approved_at=AT,
        basis="agreement 2026-114",
    )


def assign(*egress: EgressDestination, tenant: str = INSTITUTION) -> None:
    async def resolver(plugin: str, tenant_id: str) -> RecordsPolicy | None:
        if plugin != "tutor" or tenant_id != tenant:
            return None
        return RecordsPolicy(
            regime="ferpa", tenant_id=tenant, plugin="tutor", egress=egress
        )

    register_records_policy_resolver("ferpa", resolver)


def unreadable() -> None:
    async def resolver(plugin: str, tenant_id: str) -> RecordsPolicy | None:
        raise RuntimeError("the register is down")

    register_records_policy_resolver("ferpa", resolver)


def service(provider: str = "ollama", **config: Any) -> Any:
    return SimpleNamespace(config=SimpleNamespace(provider=provider, **config))


def hops_of(svc: Any) -> list[Hop]:
    return model_hops(svc, LOCAL)


async def check(svc: Any, tenant: str = INSTITUTION) -> None:
    await check_egress(hops_of(svc), regime="ferpa", plugin="tutor", tenant=tenant)


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    reset_records_policy()
    yield
    reset_records_policy()


# -- what is local -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "local"),
    [
        ("localhost", True),
        ("127.0.0.1", True),
        ("10.4.0.7", True),
        ("192.168.1.20", True),
        ("169.254.1.1", True),
        ("::1", True),
        ("[::1]", True),
        ("fd00::7", True),
        ("fe80::1", True),
        ("fe80::1%eth0", True),
        ("::ffff:10.0.0.8", True),
        ("0.0.0.0", True),
        ("gpu", True),
        ("3com", True),
        ("dead", True),  # a name, not a number: hex needs its 0x
        ("inference.default.svc", True),
        ("box.corp.local", True),
        ("api.example-hosting.com", False),
        ("8.8.8.8", False),
        ("", False),
        (None, False),
        # a public IPv6 literal has no dot, and a single label is a service name only
        # when it is a name
        ("2606:4700::1111", False),
        ("[2606:4700::1111]", False),
        ("2001:db8::1", False),  # documentation range: nobody's network
        ("::ffff:8.8.8.8", False),
        ("2002:0808:0808::1", False),  # 6to4 of 8.8.8.8
        ("64:ff9b::808:808", False),  # NAT64 of 8.8.8.8
        # an IPv4 address in a spelling the resolver reads (inet_aton): decimal, hex, octal
        ("134744072", False),  # 8.8.8.8
        ("0x08080808", False),
        ("0x7f.1", False),
        ("0177.0.0.1", False),  # 177.0.0.1, not loopback
        ("127.1", False),  # loopback, but not in a form read here: refused, not guessed
        ("100.64.0.1", False),  # shared address space is not the operator's by default
        ("198.51.100.7", False),  # documentation range
        ("10", False),
    ],
)
def test_what_counts_as_the_operators_own_network(
    host: str | None, local: bool
) -> None:
    assert internal_host(host) is local


def test_a_fallback_chain_names_its_providers() -> None:
    assert chain_providers(" ollama:a , OpenAI:b ,, ") == ["ollama", "openai"]
    assert chain_providers(None) == []


# -- the hops ------------------------------------------------------------------------------


def test_the_hops_of_a_call_are_the_model_then_every_fallback() -> None:
    hops = hops_of(
        service(
            "vllm",
            vllm_api_base="http://gpu.corp.local:8002/v1",
            fallback_chain="ollama:llama3, openai:gpt-4o",
        )
    )

    assert [(h.kind, h.provider, h.host, h.local) for h in hops] == [
        ("model", "vllm", "gpu.corp.local", True),
        ("fallback", "ollama", None, True),
        ("fallback", "openai", None, False),
    ]


def test_a_provider_called_local_that_points_at_a_hosted_endpoint_is_not_local() -> (
    None
):
    [hop] = hops_of(
        service("vllm", vllm_api_base="https://models.example-hosting.com/v1")
    )

    assert (hop.provider, hop.host, hop.local) == (
        "vllm",
        "models.example-hosting.com",
        False,
    )


def test_a_fallback_is_judged_by_its_own_endpoint_not_the_primarys() -> None:
    hops = hops_of(
        service(
            "ollama",
            api_base="http://localhost:11434",
            fallback_chain="vllm:a",
            vllm_api_base="https://hosted.example-hosting.com/v1",
        )
    )
    assert [h.local for h in hops] == [True, False]
    quiet = hops_of(
        service("ollama", api_base="http://localhost:11434", fallback_chain="vllm:a")
    )
    assert quiet[1].host is None and quiet[1].local


def test_the_endpoint_is_the_one_the_funnel_would_dial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    assert [h.local for h in hops_of(service("ollama"))] == [True]

    monkeypatch.setenv("OLLAMA_HOST", "inference.example-hosting.com:11434")
    [hosted] = hops_of(service("ollama"))
    assert (hosted.host, hosted.local) == ("inference.example-hosting.com", False)

    monkeypatch.setenv("OLLAMA_HOST", "box.corp.local:11434")
    assert [h.local for h in hops_of(service("ollama"))] == [True]

    several = service(
        "vllm",
        vllm_endpoints="http://gpu.corp.local:8002 https://api.example-hosting.com/v1",
    )
    assert [(h.host, h.local) for h in hops_of(several)] == [
        ("gpu.corp.local", True),
        ("api.example-hosting.com", False),
    ]


def test_the_local_mode_of_the_huggingface_provider_counts_and_the_hosted_one_does_not() -> (
    None
):
    local = hops_of(service("huggingface", huggingface_local=True))
    hosted = hops_of(service("huggingface", huggingface_local=False))

    assert [h.local for h in local] == [True] and [h.local for h in hosted] == [False]


def test_a_service_that_names_no_provider_is_never_local() -> None:
    assert [(h.provider, h.local) for h in hops_of(service(""))] == [("unknown", False)]


def test_a_host_that_cannot_be_read_is_not_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OLLAMA_HOST", "http://")
    assert [h.local for h in hops_of(service("ollama"))] == [False]


# -- the rule ------------------------------------------------------------------------------


async def test_without_a_policy_nothing_is_checked() -> None:
    await check(service("openai"))  # no resolver at all
    assign(tenant=OTHER)
    await check(service("openai"))  # a policy exists, but not for this institution


async def test_a_policy_keeps_local_infrastructure_open_and_closes_the_rest() -> None:
    assign()

    await check(service("ollama"))
    with pytest.raises(EgressRefused) as refused:
        await check(service("openai"))

    assert (refused.value.code, refused.value.provider) == (
        "provider_not_approved",
        "openai",
    )


async def test_an_approved_destination_is_open_by_provider_and_by_host() -> None:
    assign(approval("openai"), approval("vllm", "models.example-hosting.com"))
    hosted = service("vllm", vllm_api_base="https://models.example-hosting.com/v1")
    elsewhere = service("vllm", vllm_api_base="https://other.example-hosting.com/v1")

    await check(service("openai"))
    await check(hosted)
    with pytest.raises(EgressRefused):
        await check(elsewhere)
    with pytest.raises(EgressRefused):
        await check(service("anthropic"))


async def test_a_hosted_fallback_behind_a_local_model_is_stopped_too() -> None:
    assign()

    with pytest.raises(EgressRefused) as refused:
        await check(service("ollama", fallback_chain="ollama:a,anthropic:b"))

    assert refused.value.provider == "anthropic"


async def test_a_policy_of_another_institution_does_not_reach_this_one() -> None:
    assign(tenant=OTHER)

    await check(service("openai"), INSTITUTION)
    with pytest.raises(EgressRefused):
        await check(service("openai"), OTHER)


async def test_a_policy_that_cannot_be_read_and_was_never_known_refuses() -> None:
    unreadable()

    with pytest.raises(EgressRefused) as refused:
        await check(service("ollama"))

    assert refused.value.code == "records_policy_unavailable"
    assert refused.value.provider is None


async def test_a_policy_that_was_known_is_kept_while_the_register_is_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(seam, "CACHE_TTL_SECONDS", 0.0)
    state = {"down": False}

    async def flaky(plugin: str, tenant_id: str) -> RecordsPolicy | None:
        if state["down"]:
            raise RuntimeError("down")
        return RecordsPolicy(
            regime="ferpa",
            tenant_id=tenant_id,
            plugin=plugin,
            egress=(approval("openai"),),
        )

    register_records_policy_resolver("ferpa", flaky)
    await check(service("openai"))
    state["down"] = True

    await check(service("openai"))  # the last answer, marked stale
    with pytest.raises(EgressRefused):
        await check(service("anthropic"))  # and it still does not approve this


def test_a_hop_stands_local_approved_or_not() -> None:
    policy = RecordsPolicy(
        regime="ferpa",
        tenant_id=INSTITUTION,
        plugin="tutor",
        egress=(approval("openai"),),
    )

    assert hop_state(policy, Hop("model", "ollama", None, True)) == "local"
    assert hop_state(policy, Hop("model", "openai", None, False)) == "approved"
    assert hop_state(policy, Hop("model", "anthropic", None, False)) == "not_approved"
    assert hop_state(None, Hop("model", "openai", None, False)) == "not_approved"


@pytest.mark.parametrize(
    ("backend", "url", "expected"),
    [
        ("local", None, Hop("embeddings", "local", None, True)),
        (
            "remote",
            "http://localhost:8080",
            Hop("embeddings", "tei", "localhost", True),
        ),
        (
            "remote",
            "http://10.0.0.8:8080/embed",
            Hop("embeddings", "tei", "10.0.0.8", True),
        ),
        ("remote", "tei-box:8080", Hop("embeddings", "tei", "tei-box", True)),
        (
            "remote",
            "https://embeddings.example-hosting.com",
            Hop("embeddings", "tei", "embeddings.example-hosting.com", False),
        ),
        ("remote", None, None),
    ],
)
def test_the_embedding_service_is_a_hop_that_is_local_only_where_it_runs(
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    url: str | None,
    expected: Hop | None,
) -> None:
    config = SimpleNamespace(backend=backend, url=url)
    monkeypatch.setattr(
        "baselith.core.config.inference.get_embedding_config", lambda: config
    )

    assert embedding_hop() == expected


def test_an_unreadable_embedding_configuration_is_a_hop_that_is_not_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom() -> Any:
        raise RuntimeError("no config")

    monkeypatch.setattr("baselith.core.config.inference.get_embedding_config", boom)

    # "could not tell" must never read as "nowhere": a caller would skip the check
    assert embedding_hop() == Hop("embeddings", "tei", None, False)


def test_a_provider_the_operator_listed_but_gave_no_endpoint_is_not_shown_to_be_local() -> (
    None
):
    """An SDK default is the vendor's host unless the provider is one that runs here."""
    [hop] = model_hops(service("openai"), ("openai",))
    assert (hop.provider, hop.host, hop.local) == ("openai", None, False)

    [named] = model_hops(
        service("openai", api_base="http://gateway.corp.local/v1"), ("openai",)
    )
    assert (named.host, named.local) == (
        "gateway.corp.local",
        True,
    )  # their own gateway

    for provider in ("ollama", "vllm", "huggingface_local", "local"):
        [local] = model_hops(service(provider), (provider,))
        assert local.local, provider  # these run here when nothing says otherwise


def central(**over: Any) -> Any:
    """The deployment's own LLM configuration, as the funnel's fallback stage reads it."""
    from pydantic import SecretStr

    fields: dict[str, Any] = {
        "provider": "openai",
        "api_base": "http://gateway.corp.local/v1",
        "api_key": None,
        "openai_api_key": SecretStr("sk-test"),
        "anthropic_api_key": None,
        "huggingface_api_key": None,
        "fallback_chain": "openai:gpt-4o",
    }
    return SimpleNamespace(**{**fields, **over})


def pinned(**over: Any) -> Any:
    """A plugin's pinned service: another provider, and the deployment's fallback chain."""
    return service("ollama", fallback_chain="openai:gpt-4o", **over)


def test_a_fallback_stage_is_judged_on_the_configuration_the_funnel_builds_it_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pinned clone has no key for the deployment's default provider; the stage reads the
    deployment's own configuration, endpoint included (the funnel's credential source)."""
    monkeypatch.setattr("baselith.core.config.get_llm_config", lambda: central())

    hops = model_hops(pinned(), ("ollama", "openai"))
    assert [(h.kind, h.provider, h.host, h.local) for h in hops] == [
        ("model", "ollama", None, True),
        ("fallback", "openai", "gateway.corp.local", True),
    ]

    monkeypatch.setattr(
        "baselith.core.config.get_llm_config",
        lambda: central(api_base="https://api.example-hosting.com/v1"),
    )
    hosted = model_hops(pinned(), ("ollama", "openai"))
    assert (hosted[1].host, hosted[1].local) == ("api.example-hosting.com", False)


def test_a_fallback_stage_that_cannot_be_resolved_is_not_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken() -> Any:
        raise RuntimeError("no configuration")

    monkeypatch.setattr("baselith.core.config.get_llm_config", broken)

    hops = model_hops(pinned(), ("ollama", "openai"))

    assert [(h.provider, h.host, h.local) for h in hops] == [
        ("ollama", None, True),
        ("openai", None, False),
    ]
