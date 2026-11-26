"""The path of an MCP server identity keeps only what is plainly not a secret.

A segment survives only as a plain word (``^[A-Za-z][A-Za-z_-]{0,14}$``) or a
short version/number (``^v?[0-9]{1,3}(\\.[0-9]{1,2})?$``); every other one is
``<h:`` + the first 16 hex digits of its SHA-256 + ``>``.
"""

from __future__ import annotations

import hashlib
import re

import pytest

from baselith.core.mcp.server_identity import (
    DIGEST_HEX_CHARS,
    mask_secret_path,
    segment_looks_secret,
)
from baselith.core.mcp.tool_review import http_server_identity

pytestmark = [pytest.mark.unit]


def _h(segment: str) -> str:
    return f"<h:{hashlib.sha256(segment.encode()).hexdigest()[:16]}>"


@pytest.mark.parametrize(
    "segment",
    ["mcp", "sse", "api", "servers", "my-server", "my_server", "A", "abcdefghijklmno"],
)
def test_plain_words_are_kept(segment: str) -> None:
    assert segment_looks_secret(segment) is False
    assert mask_secret_path(f"/{segment}") == f"/{segment}"


@pytest.mark.parametrize("segment", ["v1", "2", "v2", "1.0", "v2.10", "123", "v100.99"])
def test_short_versions_and_numbers_are_kept(segment: str) -> None:
    assert segment_looks_secret(segment) is False


@pytest.mark.parametrize(
    "segment",
    [
        "abcdefghijklmnop",  # 16 letters: longer than a plain word
        "a1",  # a digit beside a letter
        "mcp2",
        "v1.2.3",
        "1234",
        "v1.234",
        "0123456789ab",  # 12 hex digits
        "aB3dE5fG7hJ9kL1m",  # 16 mixed characters
        "QwErTyUiOpAsDfGh",  # letters only, but 16 of them
        "abc%41",  # percent-encoded
        "%20",
        "file.json",  # a dot
        "-mcp",  # does not start with a letter
        "_",
        "café",  # a non-ASCII letter
        "mcp\n",  # a trailing newline is not plain
    ],
)
def test_everything_else_is_masked(segment: str) -> None:
    assert segment_looks_secret(segment) is True
    masked = mask_secret_path(f"/x/{segment}/mcp")
    assert masked == f"/x/{_h(segment)}/mcp"
    assert segment not in masked.split("/")


def test_the_digest_is_sixteen_hex_digits() -> None:
    assert DIGEST_HEX_CHARS == 16
    masked = mask_secret_path("/a1")
    assert re.fullmatch(r"/<h:[0-9a-f]{16}>", masked)


def test_empty_segments_stay_empty() -> None:
    assert mask_secret_path("") == ""
    assert mask_secret_path("/") == "/"
    assert mask_secret_path("//mcp/") == "//mcp/"


def test_a_zapier_style_capability_url_hides_its_token() -> None:
    token = "Zx9" + "qWert7" + "Yu1"  # short enough to pass the old shape rules
    identity = http_server_identity(f"https://mcp.zapier.example/api/mcp/s/{token}/mcp")
    assert identity == f"url:https://mcp.zapier.example/api/mcp/s/{_h(token)}/mcp"
    for piece in (token, token[:4], token[-4:]):
        assert piece not in identity


def test_host_and_port_are_kept_and_credentials_dropped() -> None:
    identity = http_server_identity(
        "https://user:pw@Tenant42.MCP.example:8443/v1/mcp?token=abc#f"
    )
    assert identity == "url:https://tenant42.mcp.example:8443/v1/mcp"


def test_two_urls_differing_by_a_short_secret_differ() -> None:
    first = http_server_identity("https://mcp.example.com/s/abc123/mcp")
    second = http_server_identity("https://mcp.example.com/s/abc124/mcp")
    assert first != second
    assert "abc12" not in first and "abc12" not in second
