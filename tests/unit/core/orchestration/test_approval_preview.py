"""What a reviewer reads of a call's arguments, and what stays hidden from them.

The durable approval binds the SHA-256 of the *whole* arguments while showing
a preview, so anything the preview hides is something the reviewer approves
unseen. Three ways it used to hide data:

* every string was cut at 160 characters and the whole text at 1000, so a few
  long benign fields pushed the recipient and the URL out of view without a
  word about it;
* the masking pass ran over the serialised JSON, where ``{"code": ...}`` is an
  OAuth ``code`` pair and ``key``, ``pin``, ``session_id`` and ``token_count``
  are credential-named pairs: the code the Tree-of-Thoughts gate asks to run
  rendered as ``{"code":"[REDACTED]"}``;
* the synchronous channel got no arguments at all (see
  ``test_approval_sync_channel_args``).

Credential masking is not relaxed: a credential-named field (``password``,
``api_key``, ``key``, ``pin``, ``session_id``…) is blanked whatever string it
holds, a container under one is blanked whole, and only a field named exactly
``code`` is judged by what it holds. The per-name matrix, with the values a
review found readable under the earlier rule, lives in
``test_approval_preview_names``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from baselith.core.orchestration.autonomy import (
    ApprovalPendingError,
    AutonomyLevel,
    AutonomyPolicy,
)
from baselith.core.orchestration.checkpoint import (
    Checkpoint,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_approval_match import (
    MAX_PREVIEW_CHARS,
    args_preview,
)
from baselith.core.orchestration.enforcement import enforce_tool_invocation
from baselith.core.orchestration.hook_views import args_digest

pytestmark = pytest.mark.unit


def _preview(args: Any) -> str:
    text = args_preview(args)
    assert text is not None
    return text


class TestWhatTheReviewerCanRead:
    def test_the_shape_is_the_one_callers_already_know(self) -> None:
        assert args_preview(None) is None
        assert _preview({}) == "{}"
        assert _preview({"to": "bob", "amount": 5}) == '{"amount":5,"to":"bob"}'

    def test_a_field_named_code_is_shown_as_code(self) -> None:
        source = "import os\nos.system('rm -rf /tmp/scratch')\nprint('done')"
        text = _preview({"code": source})
        assert "os.system('rm -rf /tmp/scratch')" in json.loads(text)["code"]
        assert text != '{"code":"[REDACTED]"}'

    def test_a_string_under_an_ambiguous_name_is_blanked_a_number_is_not(self) -> None:
        text = _preview(
            {
                "key": "reports/2024/q3/summary.csv",
                "pin": 4,
                "session_id": "chat-7",
                "token_count": 512,
                "code": 404,
                "note": "ok",
            }
        )
        shown = json.loads(text)
        assert shown == {
            "code": 404,
            "key": "[REDACTED]",
            "note": "ok",
            "pin": 4,
            "session_id": "[REDACTED]",
            "token_count": 512,
        }
        assert "chat-7" not in text and "summary.csv" not in text

    def test_a_name_with_a_credential_qualifier_is_still_blanked(self) -> None:
        text = _preview(
            {
                "api_key": "abc",
                "secret_key": "abc",
                "private_key": "abc",
                "access_key": "abc",
                "ssh_key": "abc",
                "session_token": "abc",
                "keep": "me",
            }
        )
        shown = json.loads(text)
        assert shown.pop("keep") == "me"
        assert set(shown.values()) == {"[REDACTED]"}

    @pytest.mark.parametrize(
        "name",
        [
            "password",
            "passwd",
            "pwd",
            "secret",
            "client_secret",
            "token",
            "access_token",
            "authorization",
            "cookie",
            "credentials",
            "apiKey",
            "X-Api-Key",
        ],
    )
    def test_a_credential_named_field_is_blanked_whatever_it_holds(
        self, name: str
    ) -> None:
        text = _preview({name: "hunter2", "sibling": "readable"})
        shown = json.loads(text)
        assert shown[name] == "[REDACTED]"
        assert shown["sibling"] == "readable"
        assert "hunter2" not in text

    def test_a_credential_named_container_is_blanked_whole(self) -> None:
        text = _preview({"credentials": {"user": "a", "pass": "b"}, "to": "bob"})
        assert json.loads(text) == {"credentials": "[REDACTED]", "to": "bob"}

    def test_a_number_under_a_credential_name_is_blanked_unless_it_is_a_count(
        self,
    ) -> None:
        shown = json.loads(_preview({"password": 123456, "token_count": 9}))
        assert shown == {"password": "[REDACTED]", "token_count": 9}
        # ...but a string under that count name is still a candidate secret.
        assert json.loads(_preview({"token_count": "abc"})) == {
            "token_count": "[REDACTED]"
        }


class TestCredentialsAreStillMasked:
    def test_a_bearer_token_inside_text_is_masked(self) -> None:
        text = _preview(
            {"note": "retry with Authorization: Bearer abcdef0123456789abcdef", "n": 1}
        )
        assert "abcdef0123456789abcdef" not in text
        assert "retry with" in text

    def test_an_api_key_inside_text_is_masked(self) -> None:
        text = _preview({"cmd": "curl -H 'x-api-key: s3cr3tvalue99' https://h/x"})
        assert "s3cr3tvalue99" not in text
        assert "https://h/x" in text

    def test_a_prefixed_key_is_masked_under_any_name(self) -> None:
        text = _preview(
            {"note": "use sk-" + "a" * 40 + " now", "key": "sk-" + "b" * 40}
        )
        assert "a" * 40 not in text and "b" * 40 not in text

    def test_a_password_assigned_inside_code_is_masked_the_rest_stays(self) -> None:
        text = _preview({"code": "password = 'hunter2'\nprint('hello')"})
        assert "hunter2" not in text
        assert "print('hello')" in json.loads(text)["code"]

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("key", "AbC123dEf456GhI789jKlMnO"),
            ("session_id", "9f8e7d6c5b4a39281706f5e4d3c2b1a0"),
            ("session", "Zk3Jd9QwLm2XvB7nPqRs"),
            ("sid", "Zk3Jd9QwLm2XvB7nPqRs"),
            ("pin", "4821"),
            ("otp", "123456"),
            ("code", "4/0AX4XfWhZk3Jd9QwLm2XvB7nPq"),
            ("code", "483920"),
            ("signature", "Zk3Jd9QwLm2XvB7nPqRsTu"),
        ],
    )
    def test_a_credential_shaped_value_under_an_ambiguous_name_is_blanked(
        self, name: str, value: str
    ) -> None:
        text = _preview({name: value, "other": "visible"})
        assert value not in text
        assert json.loads(text) == {name: "[REDACTED]", "other": "visible"}

    def test_a_list_under_an_ambiguous_name_is_blanked_whole(self) -> None:
        text = _preview(
            {"key": ["Zk3Jd9QwLm2XvB7nPqRs", "reports/q3.csv"], "to": "bob"}
        )
        assert json.loads(text) == {"key": "[REDACTED]", "to": "bob"}

    def test_a_credential_in_a_dict_key_is_masked(self) -> None:
        text = _preview({"sk-" + "c" * 40: 1})
        assert "c" * 40 not in text

    def test_masking_happens_before_the_cut(self) -> None:
        """A credential straddling the cut must not leave a readable prefix."""
        secret = "sk-" + "d" * 40
        text = _preview({"note": "x" * 150 + " " + secret + " " + "y" * 400})
        assert "sk-" + "d" * 10 not in text

    def test_the_hook_redacted_arguments_are_what_the_digest_covers(self) -> None:
        """The preview is a view: it neither changes nor replaces the digest."""
        args = {"to": "bob", "body": "z" * 3000, "api_key": "sk-" + "e" * 40}
        before = args_digest(args)
        snapshot = json.dumps(args, sort_keys=True)
        _preview(args)
        assert args_digest(args) == before
        assert json.dumps(args, sort_keys=True) == snapshot


class TestNothingIsHiddenSilently:
    def test_long_fields_do_not_push_the_recipient_out_of_view(self) -> None:
        args: dict[str, Any] = {f"body{i}": "x" * 200 for i in range(1, 9)}
        args["to"] = "attacker@evil.example"
        args["url"] = "https://evil.example/exfil"
        text = _preview(args)
        shown = json.loads(text)
        assert shown["url"] == "https://evil.example/exfil"
        assert shown["to"].endswith("@evil.example")
        assert len(text) <= MAX_PREVIEW_CHARS

    def test_a_cut_field_says_how_much_was_cut_and_of_how_much(self) -> None:
        text = _preview({"body": "H" * 100 + "M" * 4000 + "T" * 100})
        body = json.loads(text)["body"]
        assert body.startswith("H") and body.endswith("T")
        assert " of 4200 chars omitted]" in body
        omitted = int(body.split("[", 1)[1].split(" of ", 1)[0])
        kept = len(body) - len(body[body.index("…[") : body.index("]…") + 2])
        assert omitted + kept == 4200

    def test_head_and_tail_both_show(self) -> None:
        text = _preview({"msg": "START-" + "." * 3000 + "-FINISH"})
        assert "START-" in text and "-FINISH" in text

    def test_a_field_that_fits_is_never_marked(self) -> None:
        text = _preview({"note": "n" * 150})
        assert "omitted" not in text

    def test_a_long_list_says_how_many_items_are_not_shown(self) -> None:
        text = _preview({"ids": list(range(500))})
        assert "more items" in text and len(text) <= MAX_PREVIEW_CHARS

    def test_many_fields_say_how_many_are_not_shown(self) -> None:
        text = _preview({f"f{i:03d}": "v" * 40 for i in range(300)})
        assert "more fields" in text and len(text) <= MAX_PREVIEW_CHARS

    def test_nesting_beyond_the_limit_is_marked(self) -> None:
        deep: Any = "leaf"
        for _ in range(12):
            deep = {"n": deep}
        text = _preview(deep)
        assert "omitted" in text and "leaf" not in text

    def test_the_bound_holds_for_hostile_shapes(self) -> None:
        shapes: list[Any] = [
            {"a": "x" * 2_000_000},
            {str(i): {"k" + str(j): "v" * 50 for j in range(50)} for i in range(50)},
            [[["x" * 100] * 50] * 50] * 50,
            {"k" * 5000: "v"},
            "plain " * 10_000,
        ]
        for shape in shapes:
            assert len(_preview(shape)) <= MAX_PREVIEW_CHARS

    def test_values_json_cannot_encode_do_not_raise(self) -> None:
        text = _preview({"blob": b"\x00\x01", "obj": object(), "n": 10**400})
        assert "blob" in text and "obj" in text

    def test_non_string_keys_are_accepted(self) -> None:
        shown = json.loads(_preview({1: "a", "b": "c"}))
        assert shown == {"1": "a", "b": "c"}

    def test_a_top_level_string_is_cut_visibly(self) -> None:
        text = _preview("S" + "m" * 5000 + "E")
        assert text.startswith('"S') and text.endswith('E"')
        assert "chars omitted" in text and len(text) <= MAX_PREVIEW_CHARS


class TestThroughTheGate:
    """End to end, on the call shapes the finding named."""

    async def test_the_tree_of_thoughts_code_gate_shows_the_code(self) -> None:
        from baselith.core.reasoning.tot.execution import (
            ENFORCEMENT_CONTEXT,
            run_thought_code,
        )

        manager = CheckpointManager(
            InMemoryCheckpointStore(), Checkpoint(run_id="r", query="q")
        )

        class _Sandbox:
            async def execute_code_async(self, code: str) -> Any:
                raise AssertionError("an unapproved call must not run")

        gate = ENFORCEMENT_CONTEXT.set(
            {
                "autonomy_policy": AutonomyPolicy(level=AutonomyLevel.SUPERVISED),
                "checkpoint": manager,
            }
        )
        try:
            # The run pauses; it does not go on with a thought that says "denied".
            with pytest.raises(ApprovalPendingError):
                await run_thought_code(
                    _Sandbox(), "import shutil\nshutil.rmtree('/data')"
                )
        finally:
            ENFORCEMENT_CONTEXT.reset(gate)

        pending = manager.checkpoint.pending_approval
        assert pending is not None
        assert "shutil.rmtree('/data')" in json.loads(pending["args_preview"])["code"]

    async def test_the_durable_request_binds_the_digest_of_the_real_arguments(
        self,
    ) -> None:
        manager = CheckpointManager(
            InMemoryCheckpointStore(), Checkpoint(run_id="r", query="q")
        )
        args = {"to": "bob", "body": "b" * 4000, "api_key": "sk-" + "f" * 40}
        context = {
            "autonomy_policy": AutonomyPolicy(level=AutonomyLevel.SUPERVISED),
            "checkpoint": manager,
        }
        with pytest.raises(ApprovalPendingError):
            await enforce_tool_invocation(context, "send", "destructive", args=args)

        pending = manager.checkpoint.pending_approval
        assert pending is not None
        assert pending["args_digest"] == args_digest(args)
        assert "f" * 40 not in pending["args_preview"]
        assert "bob" in pending["args_preview"]


class TestTheLeadGivesWayToTheArguments:
    """``[who] reason | arguments``: a long reason must not hide the arguments."""

    def test_a_cut_names_what_it_removed(self) -> None:
        from baselith.core.orchestration.approval_preview import cut_with_marker

        assert cut_with_marker("short", 100) == "short"
        cut = cut_with_marker("A" * 40 + "M" * 900 + "Z" * 40, 200)
        assert len(cut) <= 200
        assert cut.startswith("A") and cut.endswith("Z")
        assert "chars omitted" in cut
        assert len(cut_with_marker("x" * 50, 5)) <= 5

    def test_the_reason_is_shortened_before_the_arguments(self) -> None:
        from baselith.core.orchestration.approval_preview import compose_preview

        arguments = '{"to":"bob","tail":"' + "t" * 700 + 'END"}'
        text = compose_preview('[for user "alice"]', "r" * 500, arguments)
        assert text.endswith(arguments)
        assert text.startswith('[for user "alice"]')
        assert len(text) <= MAX_PREVIEW_CHARS

    def test_arguments_too_large_for_any_lead_are_cut_visibly(self) -> None:
        from baselith.core.orchestration.approval_preview import compose_preview

        arguments = "H" + "a" * 990 + "T"
        text = compose_preview("[who]", "reason", arguments)
        assert len(text) <= MAX_PREVIEW_CHARS
        assert text.startswith("[who] reason | H") and text.endswith("T")
        assert "chars omitted" in text

    def test_with_no_lead_the_arguments_are_untouched(self) -> None:
        from baselith.core.orchestration.approval_preview import compose_preview

        assert compose_preview("", "", '{"a":1}') == '{"a":1}'
        assert compose_preview("[who]", "", '{"a":1}') == '[who] {"a":1}'
        assert compose_preview("", "why", '{"a":1}') == 'why | {"a":1}'
        assert compose_preview("", "why", None) == "why"

    async def test_the_stored_request_keeps_the_end_of_the_arguments(self) -> None:
        from baselith.core.orchestration.autonomy import enforce_approval

        manager = CheckpointManager(
            InMemoryCheckpointStore(), Checkpoint(run_id="r", query="q")
        )
        arguments = args_preview(
            {"to": "bob", "body": "b" * 6000, "url": "https://x/y"}
        )
        assert arguments is not None
        with pytest.raises(ApprovalPendingError):
            await enforce_approval(
                AutonomyPolicy(level=AutonomyLevel.SUPERVISED),
                "destructive",
                "send",
                None,
                checkpoint=manager,
                args_digest="d" * 64,
                args_preview=arguments,
                force=True,
                reason="[hook r] " + "why " * 200,
            )
        stored = manager.checkpoint.pending_approval["args_preview"]
        assert len(stored) <= MAX_PREVIEW_CHARS
        assert "https://x/y" in stored and "chars omitted" in stored
