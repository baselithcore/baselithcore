"""Signature headers a peer cannot have signed are a clean 401, never a 500.

Every value below reaches the verifier before any MAC is checked, so each one
is something an unauthenticated caller can send.
"""

from __future__ import annotations

import time
from typing import Any

import pytest
from pydantic import SecretStr

fastapi = pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from baselith.core.a2a.agent_card import AgentCard  # noqa: E402
from baselith.core.a2a.router import create_a2a_router  # noqa: E402
from baselith.core.a2a.security import (  # noqa: E402
    NONCE_HEADER,
    PEER_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    averify_signature,
    build_signature_headers,
    verify_signature,
)
from baselith.core.a2a.server import EchoA2AServer  # noqa: E402

SECRET = SecretStr("mesh-shared-secret-with-enough-entropy")
BODY = b'{"jsonrpc": "2.0", "method": "message/send", "id": "1"}'

ARABIC_INDIC = {ord(str(digit)): 0x0660 + digit for digit in range(10)}


def _verify(**override: str) -> bool:
    """Verify a freshly signed request with some of its headers replaced."""
    headers = {**build_signature_headers(BODY, SECRET), **override}
    return verify_signature(
        BODY,
        headers[TIMESTAMP_HEADER],
        headers[SIGNATURE_HEADER],
        SECRET,
        nonce_header=headers[NONCE_HEADER],
    )


class TestVerifier:
    def test_the_untouched_request_verifies(self) -> None:
        """Otherwise every rejection below could come from the helper."""
        assert _verify()

    @pytest.mark.parametrize(
        "nonce",
        ["caf\u00e9", "\u00ff" * 32, "n\u2603nce", "\U0001f600", "\ud800"],
        ids=["latin1", "high-bytes", "bmp", "astral", "lone-surrogate"],
    )
    def test_a_non_ascii_nonce_is_rejected(self, nonce: str) -> None:
        assert not _verify(**{NONCE_HEADER: nonce})

    def test_non_ascii_digits_in_the_timestamp_are_rejected(self) -> None:
        """``int()`` reads them as the current time; ASCII they are not."""
        now = str(int(time.time())).translate(ARABIC_INDIC)
        assert int(now) == pytest.approx(time.time(), abs=5)

        assert not _verify(**{TIMESTAMP_HEADER: now})
        assert not _verify(**{TIMESTAMP_HEADER: "\uff11"})

    @pytest.mark.parametrize(
        "timestamp",
        ["9" * 400, "9" * 5000, "-" + "9" * 400],
        ids=["400-digits", "5000-digits", "negative"],
    )
    def test_a_timestamp_too_long_for_the_clock_is_rejected(
        self, timestamp: str
    ) -> None:
        assert not _verify(**{TIMESTAMP_HEADER: timestamp})

    def test_a_signature_that_cannot_be_encoded_is_rejected(self) -> None:
        assert not _verify(**{SIGNATURE_HEADER: "sha256=\ud800"})

    def test_a_peer_id_with_a_trailing_newline_is_malformed(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("BASELITH_A2A_PEER_SECRETS", "alpha=secret-alpha")
        headers = build_signature_headers(BODY, SECRET)

        with caplog.at_level("WARNING"):
            assert not verify_signature(
                BODY,
                headers[TIMESTAMP_HEADER],
                headers[SIGNATURE_HEADER],
                SECRET,
                nonce_header=headers[NONCE_HEADER],
                peer_header="alpha\n",
            )
        assert "malformed peer id" in caplog.text
        assert "unknown peer" not in caplog.text

    async def test_the_async_entry_point_rejects_the_same_values(self) -> None:
        headers = build_signature_headers(BODY, SECRET)
        for timestamp, nonce in (
            (headers[TIMESTAMP_HEADER], "caf\u00e9"),
            ("9" * 400, headers[NONCE_HEADER]),
        ):
            assert not await averify_signature(
                BODY,
                timestamp,
                headers[SIGNATURE_HEADER],
                SECRET,
                nonce_header=nonce,
            )


class TestOverHttp:
    """The same values as raw header bytes, through the router."""

    _BODY = (
        b'{"jsonrpc": "2.0", "method": "message/send", "id": "1", '
        b'"params": {"message": {"role": "user", '
        b'"parts": [{"kind": "text", "text": "hi"}], "messageId": "m1"}}}'
    )

    def _post(self, monkeypatch: pytest.MonkeyPatch, header: str, value: bytes) -> Any:
        monkeypatch.setenv("BASELITH_A2A_SHARED_SECRET", "mesh-secret")
        monkeypatch.setenv("BASELITH_A2A_PEER_SECRETS", "alpha=secret-alpha")
        app = FastAPI()
        card = AgentCard(name="echo", description="echo agent")
        app.include_router(create_a2a_router(EchoA2AServer(card)))
        signed = build_signature_headers(self._BODY, SecretStr("mesh-secret"))
        # Bytes: the HTTP client refuses to encode a non-ASCII ``str`` itself,
        # while a raw socket sends whatever it likes.
        headers = {name: text.encode("ascii") for name, text in signed.items()}
        headers[header] = value
        headers["Content-Type"] = b"application/json"
        client = TestClient(app, raise_server_exceptions=False)
        return client.post("/a2a", content=self._BODY, headers=headers)

    def test_the_request_is_accepted_until_a_header_is_spoiled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Otherwise every 401 below could come from the fixture itself."""
        resp = self._post(monkeypatch, "X-Unrelated", b"caf\xe9")
        assert resp.status_code == 200

    @pytest.mark.parametrize(
        ("header", "value"),
        [
            (NONCE_HEADER, b"caf\xe9"),
            (NONCE_HEADER, b"\xff" * 32),
            (TIMESTAMP_HEADER, b"\xb2\xb3"),
            (TIMESTAMP_HEADER, b"9" * 400),
            (SIGNATURE_HEADER, b"sha256=\xe9"),
            (PEER_HEADER, b"p\xe9er"),
            (PEER_HEADER, b"alph\xe0"),
        ],
        ids=[
            "nonce-latin1",
            "nonce-high-bytes",
            "timestamp-superscript-digits",
            "timestamp-400-digits",
            "signature-latin1",
            "peer-latin1",
            "peer-near-a-known-one",
        ],
    )
    def test_the_answer_is_the_one_a_bad_mac_gets(
        self, monkeypatch: pytest.MonkeyPatch, header: str, value: bytes
    ) -> None:
        bad_mac = self._post(monkeypatch, SIGNATURE_HEADER, b"sha256=" + b"0" * 64)
        assert bad_mac.status_code == 401

        resp = self._post(monkeypatch, header, value)

        assert resp.status_code == 401
        assert resp.json() == bad_mac.json()
        assert "codec" not in resp.text and "Traceback" not in resp.text
