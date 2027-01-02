"""URLs in log lines keep only what is plainly not a secret.

``httpx`` writes ``HTTP Request: POST <full url>`` at INFO. With the filter
the core's logging configuration installs, neither a secret path segment nor
a ``?token=`` value reaches a handler.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterator

import httpx
import pytest

from baselith.core.observability.logging import configure_logging
from baselith.core.observability.logging._url_filter import (
    HTTP_CLIENT_LOGGERS,
    UrlMaskingFilter,
    install_url_masking_filter,
)
from baselith.core.observability.url_masking import mask_url, mask_urls_in_text

pytestmark = [pytest.mark.unit]

SECRET_SEGMENT = "aB3dE5" + "fG7hJ9"  # 12 mixed characters: no secret "shape"
QUERY_TOKEN = "plain" + "word"  # a plain word: masked because of its key


def _h(segment: str) -> str:
    return f"<h:{hashlib.sha256(segment.encode()).hexdigest()[:16]}>"


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@pytest.fixture
def httpx_lines() -> Iterator[list[str]]:
    target = logging.getLogger("httpx")
    saved = (target.level, list(target.filters), target.propagate)
    handler = _Capture()
    target.setLevel(logging.INFO)
    target.addHandler(handler)
    install_url_masking_filter()
    try:
        yield handler.lines
    finally:
        target.removeHandler(handler)
        target.setLevel(saved[0])
        target.filters[:] = saved[1]
        target.propagate = saved[2]


def test_the_httpx_request_line_carries_neither_secret(httpx_lines: list[str]) -> None:
    url = f"https://user:pw@mcp.example.com/api/s/{SECRET_SEGMENT}/mcp?token={QUERY_TOKEN}"
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text="ok"))
    with httpx.Client(transport=transport) as client:
        client.post(url, json={})
    assert httpx_lines, "httpx logged no request line"
    line = httpx_lines[-1]
    assert line.startswith("HTTP Request: POST https://mcp.example.com/api/s/")
    assert _h(SECRET_SEGMENT) in line
    for leaked in (SECRET_SEGMENT, QUERY_TOKEN, "user", "pw@"):
        assert leaked not in line


def test_configure_logging_installs_the_filter_once() -> None:
    import io

    from baselith.core.observability import logging as log_mod

    saved = {
        name: list(logging.getLogger(name).filters) for name in HTTP_CLIENT_LOGGERS
    }
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    try:
        for name in HTTP_CLIENT_LOGGERS:
            logging.getLogger(name).filters[:] = []
        configure_logging(level="INFO", json_output=True, stream=io.StringIO())
        configure_logging(level="INFO", json_output=True, stream=io.StringIO())
        install_url_masking_filter()
        for name in HTTP_CLIENT_LOGGERS:
            filters = logging.getLogger(name).filters
            assert sum(isinstance(f, UrlMaskingFilter) for f in filters) == 1
    finally:
        log_mod._stop_log_listener()
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)
        for name, filters in saved.items():
            logging.getLogger(name).filters[:] = filters


def _record(msg: str, *args: object) -> logging.LogRecord:
    return logging.LogRecord("httpx", logging.INFO, __file__, 1, msg, args, None)


def test_a_message_without_a_url_is_left_untouched() -> None:
    record = _record("connect_tcp.started host=%r", "mcp.example.com")
    assert UrlMaskingFilter().filter(record) is True
    assert record.msg == "connect_tcp.started host=%r"
    assert record.args == ("mcp.example.com",)


def test_masking_is_idempotent() -> None:
    record = _record("GET %s", f"https://h.example/s/{SECRET_SEGMENT}?api_key=x#frag")
    assert UrlMaskingFilter().filter(record) is True
    once = record.getMessage()
    assert mask_urls_in_text(once) == once
    again = _record(once)
    UrlMaskingFilter().filter(again)
    assert again.getMessage() == once
    assert "frag" not in once and SECRET_SEGMENT not in once


def test_a_record_that_cannot_be_formatted_is_withheld_not_raised() -> None:
    record = _record("broken %d", "not-a-number")
    assert UrlMaskingFilter().filter(record) is True
    assert "withheld" in record.getMessage()


@pytest.mark.parametrize(
    ("url", "masked"),
    [
        ("https://mcp.example.com/mcp", "https://mcp.example.com/mcp"),
        (
            "https://mcp.example.com/api/v1/mcp?page=2",
            "https://mcp.example.com/api/v1/mcp?page=2",
        ),
        (
            f"https://u:p@h.example:8443/s/{SECRET_SEGMENT}/sse?session=abc&x=ok#f",
            f"https://h.example:8443/s/{_h(SECRET_SEGMENT)}/sse?session=[REDACTED]&x=ok",
        ),
        ("https://h.example/?q=a1b2c3", "https://h.example/?q=[REDACTED]"),
        ("https://h.example/?a1b2=v", "https://h.example/?[REDACTED]"),
    ],
)
def test_mask_url(url: str, masked: str) -> None:
    assert mask_url(url) == masked


def test_every_url_in_a_text_is_masked() -> None:
    text = (
        f"POST https://a.example/s/{SECRET_SEGMENT} then wss://b.example/x?token=t ok"
    )
    out = mask_urls_in_text(text)
    assert SECRET_SEGMENT not in out and "token=t" not in out
    assert out.endswith(" ok") and out.startswith("POST https://a.example/s/<h:")


def test_an_apostrophe_inside_a_url_does_not_end_it() -> None:
    """It is legal there, and ``httpx`` leaves it as it is."""
    text = 'HTTP Request: GET https://h.example/a\'CAPABILITYSECRET/x "HTTP/1.1 200"'
    masked = mask_urls_in_text(text)
    assert "CAPABILITYSECRET" not in masked
    assert masked.endswith('/x "HTTP/1.1 200"') and mask_urls_in_text(masked) == masked


def test_the_apostrophes_around_a_url_are_not_part_of_it() -> None:
    for text in (
        "for url 'https://h.example/docs' failed",
        "{'u': 'https://h.example'}",
    ):
        assert mask_urls_in_text(text) == text
