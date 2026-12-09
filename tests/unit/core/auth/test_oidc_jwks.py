"""OIDC JWKS lifetime, transport rules and discovery.

The JWKS expires on a schedule and refreshes single-flight; the issuer and JWKS
URLs must be https (loopback excepted); the discovery document must name the
issuer it was fetched for; and neither document can stream without bound.
"""

import gzip
import threading
import time
from unittest.mock import MagicMock, patch

import httpx
import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from oidc_test_utils import (
    AUDIENCE,
    ISSUER,
    PREFIX,
    Recorder,
    forged,
    jwks_response,
    make_config,
    make_token,
    settle,
)

from baselith.core.auth import _oidc_jwks
from baselith.core.auth import oidc as oidc_module
from baselith.core.auth._oidc_http import (
    BOUNDED_ACCEPT_ENCODING,
    MAX_OIDC_RESPONSE_BYTES,
    insecure_url_reason,
    is_loopback_host,
)
from baselith.core.auth._oidc_revocation import OIDCRevocationLedger, _MemoryStore
from baselith.core.auth.oidc import OIDCVerifier
from baselith.core.auth.types import InvalidTokenError
from baselith.core.config.token_lifecycle import TokenLifecycleConfig
from baselith.core.security.bounded_body import (
    BodyTooLargeError,
    UnsupportedEncodingError,
)

_ = (AUDIENCE, pyjwt)


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def store():
    return _MemoryStore()


@pytest.fixture
def ledger(store):
    return OIDCRevocationLedger(store=store, cache_prefix=PREFIX)


def _verifier(rsa_key, ledger, **config) -> OIDCVerifier:
    return OIDCVerifier(config=make_config(**config), ledger=ledger)


@pytest.fixture
def verifier(rsa_key, ledger):
    v = _verifier(rsa_key, ledger)
    with patch.object(
        OIDCVerifier, "_resolve_signing_key", return_value=rsa_key.public_key()
    ):
        yield v


# --------------------------------------------------------------------------- #
# (a) JWKS lifetime
# --------------------------------------------------------------------------- #


def test_the_default_max_age_is_an_hour(monkeypatch):
    monkeypatch.delenv("OIDC_JWKS_MAX_AGE_SECONDS", raising=False)
    assert TokenLifecycleConfig().oidc_jwks_max_age_seconds == 3600


def test_the_max_age_binds_its_environment_variable(monkeypatch):
    monkeypatch.setenv("OIDC_JWKS_MAX_AGE_SECONDS", "900")
    assert TokenLifecycleConfig().oidc_jwks_max_age_seconds == 900


def test_a_cached_set_is_reused_inside_the_max_age(rsa_key, ledger):
    v = _verifier(rsa_key, ledger)
    with patch.object(
        oidc_module, "_pinned_get", return_value=jwks_response(rsa_key)
    ) as get:
        for _ in range(5):
            v._fetch_jwk_set()
        assert get.call_count == 1


def test_the_set_is_refetched_once_it_is_older_than_the_max_age(rsa_key, ledger):
    v = _verifier(rsa_key, ledger)
    with patch.object(
        oidc_module, "_pinned_get", return_value=jwks_response(rsa_key)
    ) as get:
        first = v._fetch_jwk_set()
        v._last_fetch_at -= 3601
        # No refresh requested: age alone triggers it, in the background, while
        # this caller is handed the set it already had.
        assert v._fetch_jwk_set() is first
        settle(v)
        assert get.call_count == 2
        assert v._fetch_jwk_set() is not first


def test_a_key_the_provider_withdrew_stops_verifying_without_a_restart(rsa_key, ledger):
    """The reported hole: it verified until the process restarted.

    The request that finds the set old is served from it (it never waits for the
    provider); the withdrawal is honoured from the request after the refresh.
    """
    v = _verifier(rsa_key, ledger)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with patch.object(oidc_module, "_pinned_get") as get:
        get.return_value = jwks_response(rsa_key, kid="k1")
        assert v._resolve_signing_key(forged("k1")) is not None

        get.return_value = jwks_response(other, kid="k2")  # k1 withdrawn
        v._last_fetch_at -= 3601
        assert v._resolve_signing_key(forged("k1")) is not None  # still the old set
        settle(v)
        with pytest.raises(KeyError):
            v._resolve_signing_key(forged("k1"))


def test_the_max_age_follows_the_lifecyclemake_config(rsa_key, ledger):
    v = OIDCVerifier(
        config=make_config(),
        lifecycle=TokenLifecycleConfig(OIDC_JWKS_MAX_AGE_SECONDS=120),
        ledger=ledger,
    )
    with patch.object(
        oidc_module, "_pinned_get", return_value=jwks_response(rsa_key)
    ) as get:
        v._fetch_jwk_set()
        v._last_fetch_at -= 119
        v._fetch_jwk_set()
        settle(v)
        assert get.call_count == 1
        v._last_fetch_at -= 2
        v._fetch_jwk_set()
        settle(v)
        assert get.call_count == 2


def test_concurrent_callers_share_one_refresh(rsa_key, ledger):
    """Single flight: the herd that finds the set old fetches it once."""
    v = _verifier(rsa_key, ledger)
    calls = []

    def slow_get(url, *, timeout):
        calls.append(url)
        time.sleep(0.05)
        return jwks_response(rsa_key)

    with patch.object(oidc_module, "_pinned_get", side_effect=slow_get):
        v._fetch_jwk_set()
        v._last_fetch_at -= 3601
        calls.clear()
        threads = [threading.Thread(target=v._fetch_jwk_set) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        settle(v)
    assert len(calls) == 1


def test_a_provider_outage_keeps_the_last_set_serving_and_says_so(
    rsa_key, ledger, monkeypatch
):
    recorder = Recorder()
    monkeypatch.setattr(_oidc_jwks, "logger", recorder)
    v = _verifier(rsa_key, ledger)
    with patch.object(oidc_module, "_pinned_get") as get:
        get.return_value = jwks_response(rsa_key)
        first = v._fetch_jwk_set()
        v._last_fetch_at -= 3601
        get.side_effect = RuntimeError("idp down")
        assert v._fetch_jwk_set() is first  # stale, not an outage for users
        settle(v)
        calls = get.call_count
        assert v._fetch_jwk_set() is first  # inside the backoff: no new call
        assert get.call_count == calls
    assert any(level == "error" for level, _, _ in recorder.records)
    assert "serving_stale" in recorder.text()


# --------------------------------------------------------------------------- #
# (b) https
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "host",
    ["localhost", "LOCALHOST", "127.0.0.1", "127.1.2.3", "::1", "[::1]", "a.localhost"],
)
def test_loopback_hosts(host):
    assert is_loopback_host(host)


@pytest.mark.parametrize(
    "host", ["idp.example.com", "localhost.evil.com", "10.0.0.5", "0.0.0.0", "", None]
)
def test_other_hosts_are_not_loopback(host):
    assert not is_loopback_host(host)


@pytest.mark.parametrize(
    "url",
    [
        "https://idp.example.com",
        "https://idp.example.com/realms/x",
        "http://localhost:8080/realms/x",
        "http://127.0.0.1:8080",
        "http://[::1]:8080",
    ],
)
def test_acceptable_urls(url):
    assert insecure_url_reason(url, "OIDC_ISSUER") is None


@pytest.mark.parametrize(
    "url",
    [
        "http://idp.example.com",
        "http://localhost.evil.com",
        "http://10.0.0.5:8080",
        "ftp://idp.example.com",
        "idp.example.com",
        "https://",
    ],
)
def test_unacceptable_urls(url):
    assert insecure_url_reason(url, "OIDC_ISSUER")


def test_the_reason_never_echoes_the_url():
    reason = insecure_url_reason(
        "http://user:pw@idp.example.com/?t=secret", "OIDC_ISSUER"
    )
    assert "pw" not in reason and "secret" not in reason
    assert "OIDC_ISSUER" in reason


@pytest.mark.parametrize(
    "overrides, variable",
    [
        ({"OIDC_ISSUER": "http://idp.example.com"}, "OIDC_ISSUER"),
        ({"OIDC_JWKS_URL": "http://idp.example.com/jwks"}, "OIDC_JWKS_URL"),
    ],
)
async def test_a_plain_http_idp_is_not_trusted(
    rsa_key, ledger, monkeypatch, overrides, variable
):
    recorder = Recorder()
    monkeypatch.setattr(oidc_module, "logger", recorder)
    v = _verifier(rsa_key, ledger, **overrides)
    assert v.is_configured is False
    with pytest.raises(InvalidTokenError, match="not configured"):
        await v.verify(make_token(rsa_key))
    assert variable in recorder.text()


def test_a_loopback_http_issuer_is_allowed(rsa_key, ledger):
    v = _verifier(
        rsa_key,
        ledger,
        OIDC_ISSUER="http://localhost:8080/realms/dev",
        OIDC_JWKS_URL="http://localhost:8080/realms/dev/certs",
    )
    assert v.is_configured


def _discovery(document):
    response = MagicMock()
    response.json.return_value = document
    response.raise_for_status.return_value = None
    return response


def _discovering(rsa_key, ledger, **config) -> OIDCVerifier:
    return _verifier(rsa_key, ledger, OIDC_JWKS_URL=None, **config)


def test_a_discovered_http_jwks_uri_is_refused(rsa_key, ledger):
    v = _discovering(rsa_key, ledger)
    document = {"issuer": ISSUER, "jwks_uri": "http://idp.example.com/jwks"}
    with patch.object(oidc_module, "_assert_issuer_safe"):
        with patch.object(
            oidc_module, "_pinned_get", return_value=_discovery(document)
        ):
            with pytest.raises(InvalidTokenError, match="jwks_uri"):
                v._jwks_uri()


def test_a_discovered_https_jwks_uri_is_used_and_remembered(rsa_key, ledger):
    v = _discovering(rsa_key, ledger)
    document = {"issuer": ISSUER, "jwks_uri": f"{ISSUER}/keys"}
    with patch.object(oidc_module, "_assert_issuer_safe"):
        with patch.object(
            oidc_module, "_pinned_get", return_value=_discovery(document)
        ) as get:
            assert v._jwks_uri() == f"{ISSUER}/keys"
            assert v._jwks_uri() == f"{ISSUER}/keys"
            assert get.call_count == 1


# --------------------------------------------------------------------------- #
# (c) Discovery issuer and body size
# --------------------------------------------------------------------------- #


def test_the_discovery_issuer_must_equal_the_configured_one(rsa_key, ledger):
    v = _discovering(rsa_key, ledger)
    document = {"issuer": "https://evil.example", "jwks_uri": f"{ISSUER}/keys"}
    with patch.object(oidc_module, "_assert_issuer_safe"):
        with patch.object(
            oidc_module, "_pinned_get", return_value=_discovery(document)
        ):
            with pytest.raises(InvalidTokenError, match="different issuer"):
                v._jwks_uri()


def test_a_discovery_document_without_an_issuer_is_refused(rsa_key, ledger):
    v = _discovering(rsa_key, ledger)
    with patch.object(oidc_module, "_assert_issuer_safe"):
        with patch.object(
            oidc_module,
            "_pinned_get",
            return_value=_discovery({"jwks_uri": f"{ISSUER}/keys"}),
        ):
            with pytest.raises(InvalidTokenError):
                v._jwks_uri()


def test_an_issuer_with_a_trailing_slash_matches_exactly(rsa_key, ledger):
    issuer = "https://tenant.auth0.com/"
    v = _discovering(rsa_key, ledger, OIDC_ISSUER=issuer)
    document = {"issuer": issuer, "jwks_uri": "https://tenant.auth0.com/jwks.json"}
    with patch.object(oidc_module, "_assert_issuer_safe"):
        with patch.object(
            oidc_module, "_pinned_get", return_value=_discovery(document)
        ) as get:
            assert v._jwks_uri() == "https://tenant.auth0.com/jwks.json"
    assert get.call_args.args[0] == (
        "https://tenant.auth0.com/.well-known/openid-configuration"
    )


class _Wire(httpx.SyncByteStream):
    """The body as a server sends it: raw bytes in 16 KiB network chunks.

    ``content=`` would make httpx hold (and decode) the body eagerly; a stream
    keeps it on the wire until the reader pulls it, like a real response.
    """

    def __init__(self, body: bytes) -> None:
        self._body = body

    def __iter__(self):
        for start in range(0, len(self._body), 16384):
            yield self._body[start : start + 16384]


def _wire(body: bytes, **headers) -> httpx.Response:
    return httpx.Response(200, headers=headers, stream=_Wire(body))


def _serve(monkeypatch, handler):
    """Route ``_pinned_get``'s HTTP client through a mock transport."""
    real = httpx.Client
    monkeypatch.setattr(
        oidc_module.httpx,
        "Client",
        lambda *a, **k: real(transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setattr(
        oidc_module, "resolve_pinned_target", lambda url: (url, "idp.example.com")
    )


def test_a_normal_body_is_read(monkeypatch):
    _serve(monkeypatch, lambda request: httpx.Response(200, json={"keys": []}))
    response = oidc_module._pinned_get(f"{ISSUER}/jwks", timeout=1)
    assert response.json() == {"keys": []}


def test_a_streamed_body_is_read_whole(monkeypatch):
    body = b'{"keys": []}'
    _serve(monkeypatch, lambda request: _wire(body))
    assert oidc_module._pinned_get(f"{ISSUER}/jwks", timeout=1).json() == {"keys": []}


def test_a_gzip_body_is_inflated(monkeypatch):
    body = gzip.compress(b'{"keys": []}')
    _serve(monkeypatch, lambda request: _wire(body, **{"content-encoding": "gzip"}))
    assert oidc_module._pinned_get(f"{ISSUER}/jwks", timeout=1).json() == {"keys": []}


def test_only_encodings_the_capped_reader_can_inflate_are_requested(monkeypatch):
    seen = {}

    def handler(request):
        seen["accept-encoding"] = request.headers["accept-encoding"]
        return httpx.Response(200, json={"keys": []})

    _serve(monkeypatch, handler)
    oidc_module._pinned_get(f"{ISSUER}/jwks", timeout=1)
    assert seen["accept-encoding"] == BOUNDED_ACCEPT_ENCODING


def test_an_oversized_body_is_refused_while_streaming(monkeypatch):
    body = b"x" * (MAX_OIDC_RESPONSE_BYTES + 1)
    _serve(monkeypatch, lambda request: _wire(body))
    with pytest.raises(BodyTooLargeError):
        oidc_module._pinned_get(f"{ISSUER}/jwks", timeout=1)


def test_a_declared_oversize_is_refused_before_reading(monkeypatch):
    consumed = []

    class _Tripwire(httpx.SyncByteStream):
        def __iter__(self):
            consumed.append(True)
            yield b"x"

    headers = {"content-length": str(MAX_OIDC_RESPONSE_BYTES + 1)}
    _serve(
        monkeypatch,
        lambda request: httpx.Response(200, headers=headers, stream=_Tripwire()),
    )
    with pytest.raises(BodyTooLargeError):
        oidc_module._pinned_get(f"{ISSUER}/jwks", timeout=1)
    assert consumed == []


def test_a_compressed_bomb_is_capped_while_it_is_inflated(monkeypatch):
    """Under the cap on the wire, 256x over it decoded: refused at the cap."""
    bomb = gzip.compress(b"0" * (MAX_OIDC_RESPONSE_BYTES * 256), compresslevel=9)
    assert len(bomb) < MAX_OIDC_RESPONSE_BYTES  # under the cap on the wire
    _serve(monkeypatch, lambda request: _wire(bomb, **{"content-encoding": "gzip"}))
    with pytest.raises(BodyTooLargeError):
        oidc_module._pinned_get(f"{ISSUER}/jwks", timeout=1)


def test_an_encoding_without_a_bounded_decoder_is_refused(monkeypatch):
    _serve(monkeypatch, lambda request: _wire(b"x", **{"content-encoding": "br"}))
    with pytest.raises(UnsupportedEncodingError):
        oidc_module._pinned_get(f"{ISSUER}/jwks", timeout=1)


def test_an_error_status_is_still_an_error(monkeypatch):
    _serve(monkeypatch, lambda request: httpx.Response(503))
    with pytest.raises(httpx.HTTPStatusError):
        oidc_module._pinned_get(f"{ISSUER}/jwks", timeout=1).raise_for_status()
