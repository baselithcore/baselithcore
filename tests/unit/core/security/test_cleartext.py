"""Where a credential may travel in the clear: the one shared rule.

A bearer token is sent over ``https``, or over plain ``http`` only to a host
that cannot be on the public internet. These tests pin the predicate, the
credential-header vocabulary and the guard every outbound client now calls.
"""

from __future__ import annotations

import re

import pytest

from baselith.core.security.cleartext import (
    InsecureCredentialTransportError,
    assert_credentials_may_travel,
    credential_header_names,
    is_credential_header,
    url_may_carry_credential,
)


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.com/v1",
        "HTTPS://api.example.com/v1",
        "http://localhost:8080/x",
        "http://localhost.localdomain/x",
        "http://127.0.0.1:9000/x",
        "http://[::1]:9000/x",
        "http://tei-embed:8080",  # single label: a compose service
        "http://tei-embed.:8080",  # trailing dot
        "http://tei.ns.svc/x",
        "http://tei.ns.svc.cluster.local/x",
        "http://a.b.cluster.local/x",
    ],
)
def test_token_may_travel(url: str) -> None:
    assert url_may_carry_credential(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.com/v1",
        "http://93.184.216.34/x",  # a public address
        "http://10.0.0.5/x",  # private, but not loopback: not trusted by default
        "http://hooks.corp.example/x",
        "ftp://api.example.com/x",
        "http:///nohost",
        "not a url",
        "",
    ],
)
def test_token_may_not_travel(url: str) -> None:
    assert url_may_carry_credential(url) is False


def test_internal_allowance_admits_private_address_literals_only() -> None:
    """An egress policy that already allows internal targets makes a private IP
    literal a LAN hop, but it never vouches for a dotted DNS name."""
    assert url_may_carry_credential("http://10.0.0.5/x", internal_allowed=True)
    assert url_may_carry_credential("http://192.168.1.4/x", internal_allowed=True)
    assert not url_may_carry_credential("http://93.184.216.34/x", internal_allowed=True)
    assert not url_may_carry_credential(
        "http://hooks.corp.example/x", internal_allowed=True
    )


@pytest.mark.parametrize(
    "name",
    [
        "Authorization",
        "authorization",
        "Proxy-Authorization",
        "X-API-Key",
        "X-Api-Key",
        "X-Auth-Token",
        "X-Amz-Security-Token",
        "Private-Token",
        "Cookie",
        "Ocp-Apim-Subscription-Key",
        "X-Routing-Token",
    ],
)
def test_credential_header_names(name: str) -> None:
    assert is_credential_header(name) is True


@pytest.mark.parametrize(
    "name",
    [
        "Content-Type",
        "Accept",
        "User-Agent",
        "X-Request-Id",
        "X-Tenant",
        "Keep-Alive",
        "Idempotency-Key",
    ],
)
def test_ordinary_headers_are_not_credentials(name: str) -> None:
    assert is_credential_header(name) is False


def test_vocabulary_covers_the_log_redaction_exact_names() -> None:
    """A name the log scrubber treats as a secret may not be sent in the clear."""
    from baselith.core.observability.redaction import _SENSITIVE_EXACT_KEYS

    for name in _SENSITIVE_EXACT_KEYS:
        assert is_credential_header(name), name


def test_credential_header_names_lists_names_only() -> None:
    found = credential_header_names(
        {"Authorization": "Bearer s3cr3t", "Accept": "x", "X-Api-Key": "k"}
    )
    assert found == ["Authorization", "X-Api-Key"]
    assert credential_header_names(None) == []
    assert credential_header_names({}) == []


def test_guard_refuses_a_credential_over_public_http_without_echoing_it() -> None:
    with pytest.raises(InsecureCredentialTransportError) as info:
        assert_credentials_may_travel(
            "http://api.example.com/x", {"Authorization": "Bearer s3cr3t-value"}
        )
    message = str(info.value)
    assert "s3cr3t-value" not in message
    assert "Authorization" in message
    assert re.search(r"\bapi\.example\.com\b", message)
    assert isinstance(info.value, ValueError)


def test_guard_does_not_echo_url_userinfo() -> None:
    with pytest.raises(InsecureCredentialTransportError) as info:
        assert_credentials_may_travel(
            "http://user:hunter2@api.example.com/x?token=abc", {"X-Api-Key": "k"}
        )
    assert "hunter2" not in str(info.value)
    assert "token=abc" not in str(info.value)


def test_guard_allows_https_loopback_and_header_free_http() -> None:
    headers = {"Authorization": "Bearer t"}
    assert_credentials_may_travel("https://api.example.com/x", headers)
    assert_credentials_may_travel("http://localhost:8000/x", headers)
    assert_credentials_may_travel("http://api.example.com/x", {"Accept": "x"})
    assert_credentials_may_travel("http://api.example.com/x", None)


def test_guard_treats_a_caller_supplied_auth_provider_as_a_credential() -> None:
    with pytest.raises(InsecureCredentialTransportError):
        assert_credentials_may_travel(
            "http://api.example.com/x", None, carries_credentials=True
        )
    assert_credentials_may_travel(
        "https://api.example.com/x", None, carries_credentials=True
    )


def test_guard_honours_the_internal_allowance() -> None:
    headers = {"Authorization": "Bearer t"}
    with pytest.raises(InsecureCredentialTransportError):
        assert_credentials_may_travel("http://10.0.0.5/x", headers)
    assert_credentials_may_travel("http://10.0.0.5/x", headers, internal_allowed=True)


def test_inference_client_keeps_its_rule() -> None:
    """The TEI client delegates to the shared predicate; its answers are unchanged."""
    from baselith.core.services.inference._http import url_may_carry_key

    assert url_may_carry_key("https://x.example.com")
    assert url_may_carry_key("http://tei-embed:8080")
    assert url_may_carry_key("http://127.0.0.1:8080")
    assert not url_may_carry_key("http://x.example.com")
    assert not url_may_carry_key("http://10.0.0.5")


@pytest.mark.parametrize(
    "url",
    [
        "http://host.docker.internal:8080/x",
        "http://host.containers.internal/x",
        "http://HOST.DOCKER.INTERNAL./x",
        "http://app.localhost:3000/x",
    ],
)
def test_names_that_point_at_the_local_machine_may_carry_a_token(url: str) -> None:
    assert url_may_carry_credential(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "http://tei.internal:8080/x",  # corporate DNS: may resolve anywhere
        "http://mcp.corp.internal/x",
        "http://printer.local/x",
        "http://router.home.arpa/x",
        "http://evil.host.docker.internal.example.com/x",
    ],
)
def test_other_dotted_private_looking_names_are_still_not_vouched_for(url: str) -> None:
    assert url_may_carry_credential(url) is False


@pytest.mark.parametrize(
    "url",
    [
        "http://134744072/x",  # 8.8.8.8 as one decimal number
        "http://0x08080808/x",  # the same, hex
        "http://0/x",
        "http://0x/x",
    ],
)
def test_a_numeric_label_is_an_address_not_a_service_name(url: str) -> None:
    assert url_may_carry_credential(url) is False


@pytest.mark.parametrize(
    "url",
    [
        "http://internal.example.com/x",  # the label is not the suffix
        "http://evil-internal.com/x",
        "http://local.example.com/x",
        "http://example.internal.evil.com/x",
    ],
)
def test_a_lookalike_of_a_reserved_suffix_is_still_a_public_name(url: str) -> None:
    assert url_may_carry_credential(url) is False


def test_a_numeric_looking_service_name_with_letters_is_still_a_service() -> None:
    assert url_may_carry_credential("http://tei2:8080") is True
    assert url_may_carry_credential("http://1password-proxy:8080") is True


@pytest.mark.parametrize(
    "url",
    [
        "http://user:pw@public.example.com/x",
        "http://token@public.example.com/x",
        "http://:pw@public.example.com/x",
    ],
)
def test_userinfo_in_the_url_is_a_credential_even_with_no_headers(url: str) -> None:
    """httpx turns it into Authorization: Basic at send time, after any header check."""
    with pytest.raises(InsecureCredentialTransportError) as caught:
        assert_credentials_may_travel(url, {"Accept": "application/json"})

    assert "pw" not in str(caught.value)
    assert "token@" not in str(caught.value)


def test_userinfo_over_https_or_to_a_service_name_is_fine() -> None:
    assert_credentials_may_travel("https://user:pw@public.example.com/x")
    assert_credentials_may_travel("http://user:pw@tei-embed:8080/x")
