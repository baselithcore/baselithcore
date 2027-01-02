"""Exact-output tests for ``redact_secrets`` / ``safe_snippet``.

These mask credentials a third party echoes back (provider error bodies,
exception text). Assertions pin the whole output: a redaction that keeps one
character of the secret, drops the JSON quotes or swallows the key is as much
a regression as one that stops matching.
"""

from __future__ import annotations

import pytest

from baselith.core.observability.redaction import (
    redact_secrets,
    redact_text,
    redact_url_credentials,
    redact_value,
    safe_snippet,
)

_JWT = "eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl"


class TestKnownSecrets:
    def test_known_secret_masked_anywhere(self):
        assert redact_secrets("err: xSEKRETx", ["SEKRET"]) == "err: x[REDACTED]x"

    def test_custom_mask_applies_to_known_secrets(self):
        assert redact_secrets("a SEKRET b", ["SEKRET"], mask="***") == "a *** b"

    def test_empty_secret_is_ignored(self):
        assert redact_secrets("plain text", [""]) == "plain text"


class TestKeyValuePairs:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("token=abc123", "token=[REDACTED]"),
            ("refresh_token: r-1 next", "refresh_token: [REDACTED] next"),
            ("client_secret = s3cr3t&x=1", "client_secret = [REDACTED]&x=1"),
            ("Authorization: Bearer abc.def", "Authorization: [REDACTED]"),
            ("X-Api-Key=k-1;", "X-Api-Key=[REDACTED];"),
            ("code=4/0AX-auth", "code=[REDACTED]"),
            # Numeric-looking credentials are still credentials (OTP, PIN).
            ("token=123456", "token=[REDACTED]"),
            ("password='1234'", "password='[REDACTED]'"),
        ],
    )
    def test_value_masked_key_and_separator_kept(self, text, expected):
        assert redact_secrets(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ('{"access_token": "ya29x"}', '{"access_token": "[REDACTED]"}'),
            ('{"client_secret":"abc"}', '{"client_secret":"[REDACTED]"}'),
            ("{'secret': 'xyz'}", "{'secret': '[REDACTED]'}"),
            ('{"password": "a\\"b"}', '{"password": "[REDACTED]"}'),
        ],
    )
    def test_json_form_keeps_quotes(self, text, expected):
        assert redact_secrets(text) == expected

    @pytest.mark.parametrize(
        "text", ["code=404", 'error "code": "500"', "CODE: 429", "error_code=abc"]
    )
    def test_status_code_is_not_a_credential(self, text):
        assert redact_secrets(text) == text

    def test_custom_mask_in_pairs(self):
        assert redact_secrets('token=t "secret": "s"', mask="#") == (
            'token=# "secret": "#"'
        )


class TestStandaloneTokens:
    def test_bare_bearer_token(self):
        assert redact_secrets("sent Bearer abcdefgh123 ok") == (
            "sent Bearer [REDACTED] ok"
        )

    @pytest.mark.parametrize(
        "token",
        [
            "eyJhbGciOiJI.eyJzdWIiOiIx.c2lnbmF0dXJl",
            "ya29.a0AfH6SMBx-abcdef",
            "1//0gREFRESH-token-abcdefgh",
        ],
    )
    def test_jwt_and_google_tokens(self, token):
        assert redact_secrets(f"echo {token} end") == "echo [REDACTED] end"

    def test_custom_mask_on_bearer_and_jwt(self):
        out = redact_secrets("Bearer abcdefgh123 eyJhbGciOiJI.eyJzdWIiOiIx.x", mask="#")
        assert out == "Bearer # #"


class TestSafeSnippet:
    def test_default_limit_is_200(self):
        assert len(safe_snippet("a" * 500)) == 200

    def test_control_chars_collapse_to_single_spaces(self):
        assert safe_snippet("a\nb\r\n\tc   d") == "a b c d"

    def test_redacts_before_cutting(self):
        # The secret straddles the limit: no readable prefix may survive.
        out = safe_snippet("token=" + "s" * 300, limit=12)
        assert out == "token=[REDAC"

    def test_known_secrets_and_mask_are_forwarded(self):
        assert safe_snippet("x SEK y", ["SEK"], mask="#") == "x # y"

    def test_reads_at_most_4096_chars(self):
        out = safe_snippet("a" * 4096 + " token=leak", limit=10_000)
        assert out == "a" * 4096


class TestTextForStorage:
    """``redact_text``: what a stored query or answer goes through."""

    def test_emails_and_credentials_are_both_masked(self):
        assert (
            redact_text("write to maria@example.com, password=hunter22")
            == "write to mar***@example.com, password=[REDACTED]"
        )

    def test_custom_mask(self):
        assert redact_text("password=hunter22", mask="***") == "password=***"


class TestLogValue:
    """``redact_value``: the pass every structured log field goes through."""

    def test_a_token_with_no_credential_word_around_it(self):
        assert redact_value(f"got {_JWT} back") == "got [REDACTED] back"

    def test_a_bearer_token_outside_ascii_text(self):
        assert redact_value(f"è arrivato {_JWT}") == "è arrivato [REDACTED]"

    @pytest.mark.parametrize("blank", [None, ""])
    def test_an_absent_credential_is_not_reported_as_one(self, blank):
        assert redact_value({"password": blank}) == {"password": blank}

    @pytest.mark.parametrize(
        "text", ['{"password": null}', "password=None", 'password=""']
    )
    def test_an_absent_value_in_text_is_kept(self, text):
        assert redact_value(text) == text


class TestUrlInsideText:
    """A driver's error message quotes the connection string it was given."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (
                "Error 111 connecting to redis://app:hunter2@cache:6379/0.",
                "Error 111 connecting to redis://[REDACTED]@cache:6379/0.",
            ),
            # Without the mask the e-mail pass kept "hun***@db.example.com".
            (
                "postgres://app:hunter2@db.example.com/x refused",
                "postgres://[REDACTED]@db.example.com/x refused",
            ),
            ("redis://:hunter2@cache", "redis://[REDACTED]@cache"),
            ("redis://u:hun@ter2@cache", "redis://[REDACTED]@cache"),
            ("https://hunter2@git.test/r", "https://[REDACTED]@git.test/r"),
            (
                "è a://u:hunter2@b, poi c://u:hunter3@d",
                "è a://[REDACTED]@b, poi c://[REDACTED]@d",
            ),
        ],
    )
    def test_the_userinfo_is_masked_everywhere(self, text, expected):
        assert redact_value(text) == expected
        assert redact_secrets(text) == expected
        assert redact_text(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "https://host:8443/@scope/pkg",
            "https://host?next=@home",
            "https://host#@home",
            "see https://host then @home",
            '{"url": "https://host", "user": "@home"}',
            "{'url': 'https://host', 'user': '@home'}",
            "<https://host><@home>",
            "://@host",
        ],
    )
    def test_an_at_sign_outside_the_authority_is_kept(self, text):
        assert redact_value(text) == text
        assert redact_secrets(text) == text

    def test_custom_mask(self):
        text = "redis://u:hunter2@cache"
        assert redact_secrets(text, mask="***") == "redis://***@cache"
        text = "redis://u:hunter2@cache.test"
        assert redact_text(text, mask="***") == "redis://***@cache.test"


class TestUnparseableUrl:
    """A URL ``urlsplit`` refuses may still carry a password."""

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("redis://u:pw@host:port/0", "redis://host:port/0"),
            ("//u:pw@host:port/0", "//host:port/0"),
            # No authority to keep: nothing before the last '@' is safe.
            (" //u:pw@[bad", "[bad"),
            ("redis:\n//u:pw@[bad", "[bad"),
            ("redis:/\t/u:pw@host:port/0", "host:port/0"),
            ("x://[bad", "x://[bad"),
            (" //[bad", " //[bad"),
        ],
    )
    def test_userinfo_is_dropped(self, url, expected):
        assert redact_url_credentials(url) == expected


class TestUnescapedDelimiterInPassword:
    """A generated password often holds a ``/``, and nobody escapes it.

    The authority then ends inside the password, no user or password is found,
    and the URL used to come back whole.
    """

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("redis://:s3/cr@host:6379/0", "redis://host:6379/0"),
            ("redis://u:s3/cr@host:6379/0", "redis://host:6379/0"),
            ("redis://u:s3/c/r@host:6379", "redis://host:6379"),
            ("redis://u:s3/c@r@host:6379", "redis://host:6379"),
            ("postgres+asyncpg://u:s3/cr@host/db", "postgres+asyncpg://host/db"),
            ("redis://u:s3?cr@host:6379", "redis://host:6379"),
            ("redis://u:s3#cr@host:6379", "redis://host:6379"),
            # The part before the '/' reads as a port, or as nothing.
            ("redis://:12/cr@host:6379/0", "redis://host:6379/0"),
            ("redis://:/cr@host:6379/0", "redis://host:6379/0"),
        ],
    )
    def test_the_password_is_dropped(self, url, expected):
        assert redact_url_credentials(url) == expected

    @pytest.mark.parametrize(
        "url",
        [
            "https://example.com/@user/post",
            "https://example.com:8443/@user/post",
            "https://example.com?mail=a@b.co",
            "redis://h:99999/a@b/c",
            "redis://h:/a@b",
            "redis://host:bad/0",
            "redis:///0",
            "mailto:a@b.co",
            "/var/run/redis@1.sock",
        ],
    )
    def test_an_at_sign_that_is_not_userinfo_is_kept(self, url):
        assert redact_url_credentials(url) == url
