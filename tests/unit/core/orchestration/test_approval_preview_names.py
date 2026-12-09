"""What each argument name does to the value under it in an approval preview.

The preview is stored durably and returned by the approvals API, so it must show
no more than the view it replaced did, except for two things: the source text of
a field named exactly ``code`` (the Tree-of-Thoughts ``execute_code`` gate) and
bare numbers. A first version of the rewrite blanked a value under ``key``,
``pin``, ``otp``, ``totp``, ``sig``, ``signature``, ``session``, ``sid`` and
``session_id`` only when it *looked* like a credential, and a review found
``{"key": "hunter2"}``, a base32 TOTP seed and a passphrase readable. These
tests pin the rule that replaced it:

* a string under any credential-bearing name is blanked whatever it holds;
* a mapping or a list under one is blanked whole, so no leaf of it shows;
* a bare number or boolean is readable under the ambiguous names and under a
  count name, except a 4 to 10 digit number under ``pin``/``otp``/``totp``;
* only the bare name ``code`` is judged by its value;
* credentials written inside free text are still masked in every position.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from baselith.core.orchestration.approval_preview import args_preview
from baselith.core.orchestration.approval_preview_names import (
    CODE,
    PLAIN,
    classify_key,
    code_looks_like_credential,
)

pytestmark = pytest.mark.unit

MASK = "[REDACTED]"

AMBIGUOUS = (
    "key",
    "pin",
    "otp",
    "totp",
    "sig",
    "signature",
    "session",
    "sid",
    "session_id",
)
STRONG = (
    "password",
    "passwd",
    "secret",
    "client_secret",
    "token",
    "access_token",
    "authorization",
    "cookie",
    "credentials",
    "api_key",
    "apiKey",
    "X-Api-Key",
    "ssh_key",
    "session_token",
)
#: The values a review showed in clear under the ambiguous names.
LEAKED = (
    "hunter2",
    "correct horse battery staple",
    "my-super-secret-passphrase-2024",
    "0123456789abcdef",
    "JBSWY3DPEHPK3PXP",
    "abcd",
    "a b",
    'say "hi"',
    "pässwörd",
    "x" * 3000,
    "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo=\nQUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo=",
    "reports/2024/q3/summary.csv",
    "chat-7",
)


def _preview(args: Any) -> str:
    text = args_preview(args)
    assert text is not None
    return text


class TestAStringUnderACredentialNameIsBlanked:
    @pytest.mark.parametrize("name", [*AMBIGUOUS, *STRONG])
    @pytest.mark.parametrize("value", LEAKED)
    def test_whatever_it_holds(self, name: str, value: str) -> None:
        text = _preview({name: value, "sibling": "readable"})
        assert json.loads(text) == {name: MASK, "sibling": "readable"}
        assert value not in text

    @pytest.mark.parametrize("name", ["Key", "KEY", "sessionId", "Session-Id", "SID"])
    def test_whatever_the_spelling(self, name: str) -> None:
        assert json.loads(_preview({name: "hunter2"})) == {name: MASK}

    @pytest.mark.parametrize("name", ["cache_key", "chat_session_id", "s3_key"])
    def test_a_benign_qualifier_does_not_unblank_it(self, name: str) -> None:
        assert json.loads(_preview({name: "reports/q3.csv"})) == {name: MASK}


class TestAContainerUnderACredentialNameIsBlankedWhole:
    @pytest.mark.parametrize("name", [*AMBIGUOUS, *STRONG])
    def test_a_mapping(self, name: str) -> None:
        text = _preview(
            {name: {"v": "hunter2", "inner": {"id": "hunter3"}}, "to": "bob"}
        )
        assert json.loads(text) == {name: MASK, "to": "bob"}
        assert "hunter" not in text

    @pytest.mark.parametrize("name", [*AMBIGUOUS, *STRONG])
    def test_a_list_or_a_set_or_a_tuple(self, name: str) -> None:
        for container in (["hunter2", {"v": "hunter3"}], ("hunter2",), {"hunter2"}):
            text = _preview({name: container})
            assert json.loads(text) == {name: MASK}
            assert "hunter" not in text

    def test_the_reviewers_two_cases(self) -> None:
        assert json.loads(_preview({"key": {"v": "hunter2"}})) == {"key": MASK}
        assert json.loads(_preview({"session": {"id": "hunter2"}})) == {"session": MASK}

    def test_a_credential_deep_in_the_arguments_is_still_found_by_its_name(
        self,
    ) -> None:
        args = {"a": [{"b": {"session": {"id": "hunter2"}, "ok": "fine"}}]}
        text = _preview(args)
        assert "hunter2" not in text and "fine" in text

    def test_no_string_under_a_credential_name_ever_shows(self) -> None:
        """The property, over every name, every value and three nestings."""
        for name in (*AMBIGUOUS, *STRONG):
            for value in LEAKED:
                shapes = [
                    {name: value},
                    {name: [value]},
                    {name: {"x": value}},
                    {"o": {name: value}},
                    [{name: value}],
                    {"o": [{name: [{"k": value}]}]},
                ]
                for shape in shapes:
                    text = _preview(shape)
                    if len(value) > 20:  # a short value may occur in a name or a mask
                        assert value not in text, (name, shape)
                    assert json.loads(text) is not None
                    assert "hunter2" not in text


class TestNumbers:
    @pytest.mark.parametrize("name", AMBIGUOUS)
    def test_a_bare_number_or_boolean_is_readable_under_an_ambiguous_name(
        self, name: str
    ) -> None:
        shown = json.loads(_preview({name: 7, "f": 1.5, "g": 0}))
        assert shown[name] == 7
        assert json.loads(_preview({name: True})) == {name: True}
        assert json.loads(_preview({name: 2.5})) == {name: 2.5}

    def test_the_reviewers_numbers(self) -> None:
        assert json.loads(_preview({"pin": 4})) == {"pin": 4}
        assert json.loads(_preview({"token_count": 512, "max_tokens": 100})) == {
            "max_tokens": 100,
            "token_count": 512,
        }

    @pytest.mark.parametrize("name", ["pin", "otp", "totp"])
    @pytest.mark.parametrize("number", [1234, 482913, 12345678, -482913])
    def test_a_code_sized_number_under_a_digit_name_is_a_code(
        self, name: str, number: int
    ) -> None:
        assert json.loads(_preview({name: number})) == {name: MASK}

    def test_a_number_too_big_to_be_a_count_is_blanked(self) -> None:
        assert json.loads(_preview({"key": 10**30})) == {"key": MASK}

    @pytest.mark.parametrize("name", ["password", "api_key", "secret", "authorization"])
    def test_a_number_under_a_credential_name_proper_is_blanked(
        self, name: str
    ) -> None:
        assert json.loads(_preview({name: 123456, "n": 1})) == {name: MASK, "n": 1}
        assert json.loads(_preview({name: True})) == {name: MASK}

    def test_a_count_name_shows_its_number_and_blanks_its_string(self) -> None:
        assert json.loads(_preview({"token_count": 9})) == {"token_count": 9}
        assert json.loads(_preview({"token_count": "abc"})) == {"token_count": MASK}

    def test_a_missing_value_under_a_credential_name_is_blanked(self) -> None:
        assert json.loads(_preview({"key": None})) == {"key": MASK}


class TestTheBareNameCode:
    def test_python_source_is_readable(self) -> None:
        source = (
            "import os\n"
            "def run(path):\n"
            "    total = sum(len(f) for f in os.listdir(path)); return total\n"
            "print(run('/tmp/scratch'))\n"
        )
        shown = json.loads(_preview({"code": source}))
        assert shown["code"] == source

    @pytest.mark.parametrize(
        "source",
        [
            "x = f(1); y: int = 2",
            "result = {'a': 1}",
            "import shutil\nshutil.rmtree('/data')",
            "if a:\n    b()",
            "for i in range(3): print(i)",
            "ok",
            "404",
            "a.b.c",
        ],
    )
    def test_text_with_source_punctuation_or_lines_is_readable(
        self, source: str
    ) -> None:
        assert json.loads(_preview({"code": source})) == {"code": source}

    @pytest.mark.parametrize(
        "value",
        [
            "482913",
            "4829",
            "AB12-CD34",
            "9f8e7d6c5b4a",
            "abcd",
            "print",
            "  482913  ",
            "ABCD-EFGH-IJKL-MNOP1",
            "JBSWY3DPEHPK3PXP",
            "Zk3Jd9QwLm2XvB7nPqRs",
            "4/0AX4XfWhZk3Jd9QwLm2XvB7nPq",
            "9f8e7d6c5b4a39281706f5e4d3c2b1a0",
            "A" * 30 + "1",
        ],
    )
    def test_a_verification_code_or_an_unbroken_token_is_blanked(
        self, value: str
    ) -> None:
        text = _preview({"code": value, "other": "visible"})
        assert json.loads(text) == {"code": MASK, "other": "visible"}
        assert value.strip() not in text

    def test_a_code_given_as_a_number_is_blanked_when_it_is_a_code(self) -> None:
        assert json.loads(_preview({"code": 482913})) == {"code": MASK}
        assert json.loads(_preview({"code": 404})) == {"code": 404}

    def test_a_very_long_unbroken_token_is_blanked(self) -> None:
        value = "Zk3Jd9QwLm2XvB7nPqRs" * 400
        assert json.loads(_preview({"code": value})) == {"code": MASK}

    def test_the_name_is_bare_or_it_is_another_name(self) -> None:
        assert classify_key("code") is CODE
        assert classify_key("Code") is CODE
        assert classify_key("verification_code") is PLAIN
        # ``auth`` and ``otp`` are credential words: the name is credential-bearing.
        assert classify_key("auth_code").hard
        assert classify_key("otp_code").hard
        assert json.loads(_preview({"auth_code": "import os"})) == {"auth_code": MASK}

    def test_a_list_of_sources_under_code_is_judged_item_by_item(self) -> None:
        shown = json.loads(_preview({"code": ["x = f(1); y = 2", "482913"]}))
        assert shown == {"code": ["x = f(1); y = 2", MASK]}

    @pytest.mark.parametrize(
        ("text", "blanked"),
        [
            ("482913", True),
            ("abc", False),
            ("a" * 13 + "1", True),
            ("a" * 13, False),
            ("Zk3Jd9QwLm2X-vB7nPq", True),
            ("x = 1", False),
            ("hello world", False),
            ("", False),
        ],
    )
    def test_the_shape_test_directly(self, text: str, blanked: bool) -> None:
        assert code_looks_like_credential(text) is blanked


class TestCredentialsInsideTextStayMasked:
    """The text pass is unchanged: it masks a credential in every position."""

    SECRET_TEXTS = (
        ("Authorization: Bearer abcdef0123456789abcdef", "abcdef0123456789abcdef"),
        ("curl -H 'x-api-key: s3cr3tvalue99' https://h/x", "s3cr3tvalue99"),
        ("use sk-" + "a" * 40 + " now", "a" * 40),
        ("Authorization: Basic dXNlcjpodW50ZXIy", "dXNlcjpodW50ZXIy"),
        ("fetch https://user:hunter2pw@host.example/path", "hunter2pw"),
        ("password = 'hunter2pw'\nprint('hello')", "hunter2pw"),
        (
            "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n"
            "-----END PRIVATE KEY-----",
            "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC",
        ),
        (
            "tok eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N",
            "eyJzdWIiOiIxMjM0NTY3ODkwIn0",
        ),
    )

    @pytest.mark.parametrize(("text", "secret"), SECRET_TEXTS)
    @pytest.mark.parametrize("position", ["code", "body", "nested", "list", "top"])
    def test_in_every_position(self, text: str, secret: str, position: str) -> None:
        args: Any = {
            "code": {"code": "import os\n" + text},
            "body": {"body": text},
            "nested": {"a": {"b": [{"msg": text}]}},
            "list": {"lines": ["first", text]},
            "top": text,
        }[position]
        shown = _preview(args)
        assert secret not in shown

    def test_the_rest_of_the_source_stays_readable(self) -> None:
        shown = json.loads(_preview({"code": "password = 'hunter2pw'\nprint('hello')"}))
        assert "hunter2pw" not in shown["code"]
        assert "print('hello')" in shown["code"]


class TestTheDigestIsOverTheRealArguments:
    def test_building_the_preview_changes_nothing(self) -> None:
        from baselith.core.orchestration.hook_views import args_digest

        args = {"key": "hunter2", "pin": 4, "code": "x = f(1)", "to": "bob"}
        before = args_digest(args)
        _preview(args)
        assert args_digest(args) == before
        assert args == {"key": "hunter2", "pin": 4, "code": "x = f(1)", "to": "bob"}

    def test_a_blanked_field_does_not_change_what_a_cut_announces(self) -> None:
        text = _preview({"key": "hunter2", "body": "H" * 100 + "M" * 4000 + "T" * 100})
        body = json.loads(text)["body"]
        assert " of 4200 chars omitted]" in body
