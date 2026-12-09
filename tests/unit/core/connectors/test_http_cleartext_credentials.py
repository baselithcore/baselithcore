"""``ConnectorHttp`` never attaches a credential to a plain-http public host."""

from __future__ import annotations

import httpx
import pytest

from baselith.core.connectors import ConnectorEgressError, ConnectorHttp
from baselith.core.security.http import create_hardened_async_client
from baselith.core.security.ssrf import SsrfPolicy

TOKEN = "Bearer s3cr3t-token-value"


def _http(spec, rec, **kwargs) -> ConnectorHttp:
    return ConnectorHttp(spec, transport=httpx.MockTransport(rec), **kwargs)


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": TOKEN},
        {"X-Api-Key": "abcdefgh12345678"},
        {"Cookie": "session=abcdefgh12345678"},
    ],
)
async def test_credential_header_over_plain_http_is_refused(spec, recorder, headers):
    rec = recorder(httpx.Response(200, json={"ok": True}))
    http = _http(spec, rec)
    with pytest.raises(ConnectorEgressError) as info:
        await http.request("GET", "http://api.acme.test/v1/ping", headers=headers)
    assert rec.requests == []  # nothing left the process
    for value in headers.values():
        assert value not in str(info.value)
    await http.aclose()


async def test_auth_of_an_injected_client_over_plain_http_is_refused(spec, recorder):
    rec = recorder(httpx.Response(200))
    client = create_hardened_async_client(
        SsrfPolicy(allowed_hosts=spec.allowed_hosts),
        auth=("user", "password-123"),
        transport=httpx.MockTransport(rec),
    )
    http = ConnectorHttp(spec, client=client)
    with pytest.raises(ConnectorEgressError):
        await http.request("GET", "http://api.acme.test/v1/ping")
    assert rec.requests == []
    await client.aclose()


async def test_default_header_of_an_injected_client_is_checked_too(spec, recorder):
    rec = recorder(httpx.Response(200))
    client = create_hardened_async_client(
        SsrfPolicy(allowed_hosts=spec.allowed_hosts),
        headers={"Authorization": TOKEN},
        transport=httpx.MockTransport(rec),
    )
    http = ConnectorHttp(spec, client=client)
    with pytest.raises(ConnectorEgressError):
        await http.request("GET", "http://api.acme.test/v1/ping")
    assert rec.requests == []
    await client.aclose()


async def test_refusal_does_not_count_against_the_circuit_breaker(spec, recorder):
    rec = recorder(httpx.Response(200, json={"ok": True}))
    http = _http(spec, rec)
    for _ in range(10):
        with pytest.raises(ConnectorEgressError):
            await http.request(
                "GET", "http://api.acme.test/x", headers={"Authorization": TOKEN}
            )
    resp = await http.request(
        "GET", "https://api.acme.test/x", headers={"Authorization": TOKEN}
    )
    assert resp.json() == {"ok": True}
    await http.aclose()


async def test_https_with_credentials_is_unchanged(spec, recorder):
    rec = recorder(httpx.Response(200, json={"ok": True}))
    http = _http(spec, rec)
    resp = await http.request(
        "GET", "https://api.acme.test/v1/ping", headers={"Authorization": TOKEN}
    )
    assert resp.json() == {"ok": True}
    assert rec.requests[0].headers["authorization"] == TOKEN
    await http.aclose()


async def test_plain_http_without_a_credential_is_unchanged(spec, recorder):
    rec = recorder(httpx.Response(200, json={"ok": True}))
    http = _http(spec, rec)
    resp = await http.request(
        "GET", "http://api.acme.test/v1/ping", headers={"Accept": "application/json"}
    )
    assert resp.json() == {"ok": True}
    await http.aclose()


async def test_userinfo_in_the_url_over_plain_http_is_refused(spec, recorder):
    """httpx would turn ``user:pw@`` into Authorization: Basic at send time."""
    rec = recorder(httpx.Response(200, json={"ok": True}))
    http = _http(spec, rec)
    with pytest.raises(ConnectorEgressError) as info:
        await http.request("GET", "http://user:pw-secret@api.acme.test/v1/ping")
    assert rec.requests == []
    assert "pw-secret" not in str(info.value)
    await http.aclose()
