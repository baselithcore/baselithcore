"""The redirect matcher refuses a URI a browser reads differently than it does.

The loopback exemption compares parsed hosts, and ``urllib`` does not parse a
URL the way a browser does: ``http://evil.example\\@127.0.0.1/cb`` is the host
``127.0.0.1`` to one and ``evil.example`` to the other. The matcher is the last
thing between a request and the address an authorization code is sent to, so
it must not depend on its caller having checked first.
"""

from __future__ import annotations

import pytest

from baselith.core.auth.oauth import (
    ClientType,
    GrantType,
    InvalidRequestError,
    OAuthClient,
    validate_authorization_request,
    validate_redirect_uri,
)

_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def _client(*redirect_uris: str) -> OAuthClient:
    return OAuthClient(
        client_id="cli-1",
        client_type=ClientType.PUBLIC,
        redirect_uris=redirect_uris or ("http://127.0.0.1/cb",),
        grant_types=frozenset({GrantType.AUTHORIZATION_CODE}),
        allowed_scopes=frozenset({"chat:read"}),
    )


#: Each of these names the loopback host to ``urllib`` and another address, or
#: an extra piece the matcher never compared, to a browser.
_READ_TWO_WAYS = [
    "http://evil.example\\@127.0.0.1/cb",
    "http://127.0.0.1:1/cb#@evil.example/",
    "http://evil.example@127.0.0.1/cb",
    "http://user:pw@127.0.0.1:8080/cb",
    "http://127.0.0.1\\cb",
    "http://127.0.0.1 /cb",
    "http://127.0.0.1/cb\t",
    "http://127.0.0.1/cb\r\nLocation: https://evil.example",
    "http://127.0.0.1/cb\x00",
    "http://127.0.0.1/cb\x7f",
    "http://127.0.0.1:port/cb",
    "http://[::1/cb",
    "HTTP://127.0.0.1:5000/cb",
    "http://127.0.0.1:5000/cb?",
    "//127.0.0.1/cb",
    "/cb",
    "",
]


@pytest.mark.parametrize("uri", _READ_TWO_WAYS)
def test_a_uri_with_two_readings_matches_no_registration(uri: str) -> None:
    with pytest.raises(InvalidRequestError):
        validate_redirect_uri(_client(), uri)


@pytest.mark.parametrize(
    "uri",
    ["http://evil.example\\@127.0.0.1/cb", "http://127.0.0.1:1/cb#@evil.example/"],
)
def test_an_authorization_request_cannot_carry_one_either(uri: str) -> None:
    with pytest.raises(InvalidRequestError):
        validate_authorization_request(
            _client(),
            redirect_uri=uri,
            scope=frozenset({"chat:read"}),
            state="s",
            code_challenge=_CHALLENGE,
            code_challenge_method="S256",
            resource=None,
            known_resources=frozenset(),
        )


def test_a_stored_uri_with_two_readings_is_not_matched_by_being_equal() -> None:
    stored = "http://evil.example\\@127.0.0.1/cb"

    with pytest.raises(InvalidRequestError):
        validate_redirect_uri(_client(stored), stored)


def test_path_parameters_are_part_of_the_loopback_path() -> None:
    with pytest.raises(InvalidRequestError):
        validate_redirect_uri(_client(), "http://127.0.0.1:5000/cb;x=1")


def test_registered_path_parameters_must_be_presented() -> None:
    with pytest.raises(InvalidRequestError):
        validate_redirect_uri(
            _client("http://127.0.0.1/cb;x=1"), "http://127.0.0.1:5000/cb"
        )


@pytest.mark.parametrize(
    ("registered", "requested"),
    [
        ("https://app.example/cb", "https://app.example/cb"),
        ("https://app.example/cb?tenant=acme", "https://app.example/cb?tenant=acme"),
        ("http://127.0.0.1/cb", "http://127.0.0.1:53124/cb"),
        ("http://[::1]/cb", "http://[::1]:53124/cb"),
        ("http://127.0.0.1/cb;x=1", "http://127.0.0.1:53124/cb;x=1"),
        ("http://127.0.0.1/cb?a=1", "http://127.0.0.1:53124/cb?a=1"),
        ("com.example.app:/oauth2redirect", "com.example.app:/oauth2redirect"),
        ("com.example.app://callback", "com.example.app://callback"),
    ],
)
def test_an_ordinary_redirect_uri_still_matches(
    registered: str, requested: str
) -> None:
    assert validate_redirect_uri(_client(registered), requested) == requested
