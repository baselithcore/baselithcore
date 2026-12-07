"""A redaction must not be defeated by text the view normalised and the call did not.

The argument view a hook reads is normalised (NFKC, invisible characters
stripped), so a hook can detect an IBAN written with a zero-width space and
ask for ``RedactArgs``. The real arguments still carry the obfuscation: the
applier tries the normalised form of every selected leaf too and masks the
whole leaf when only that form matches, and ``require_match=True`` turns a
pass that changed nothing into a refusal.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from baselith.core.orchestration.enforcement import enforce_tool_invocation
from baselith.core.orchestration.hook_decisions import RedactArgs, ToolHookDenied
from baselith.core.orchestration.hook_views import redaction_result
from baselith.core.orchestration.hooks import ToolHookEvent, ToolHookRegistry

pytestmark = [pytest.mark.unit]

IBAN = "DE89370400440532013000"
CARD = "4111 1111 1111 1111"
_ZWSP = "\u200b"
_SOFT_HYPHEN = "\u00ad"


def _fullwidth(text: str) -> str:
    """Letters and digits as their fullwidth forms (NFKC folds them back)."""
    return "".join(chr(ord(ch) + 0xFEE0) if ch.isalnum() else ch for ch in text)


_OBFUSCATED = [
    ("iban", f"pay {IBAN[:4]}{_ZWSP}{IBAN[4:]} now", IBAN),
    ("iban", f"pay {IBAN[:6]}{_SOFT_HYPHEN}{IBAN[6:]} now", IBAN),
    ("iban", f"pay {_fullwidth(IBAN[:2])}{IBAN[2:]} now", IBAN[2:]),
    ("credit_card", f"card {CARD[:9]}{_ZWSP}{CARD[9:]}", CARD[10:]),
    ("email", f"write to jo{_ZWSP}hn@example.com", "example.com"),
]


@pytest.mark.parametrize(("kind", "text", "secret"), _OBFUSCATED)
def test_an_obfuscated_value_is_masked_as_a_whole_leaf(
    kind: str, text: str, secret: str
) -> None:
    args = {"note": text, "other": "keep me"}
    before = copy.deepcopy(args)
    result = redaction_result(args, [RedactArgs((kind,))])
    assert result.args["note"] == f"[{kind.upper()}_REDACTED]"
    assert result.args["other"] == "keep me"
    assert result.matches == 1
    assert secret not in repr(result.args)
    assert args == before  # the caller's object is never mutated


@pytest.mark.parametrize(("kind", "text", "secret"), _OBFUSCATED)
def test_require_match_holds_for_every_obfuscation(
    kind: str, text: str, secret: str
) -> None:
    # Masked, so the obligation is met and the call may go on, masked.
    result = redaction_result({"note": text}, [RedactArgs((kind,), require_match=True)])
    assert secret not in repr(result.args)


def test_plain_matches_are_masked_in_place_as_before() -> None:
    args = {"note": f"pay {IBAN} and mail a@x.com", "n": [f"x {IBAN}"]}
    result = redaction_result(args, [RedactArgs(("iban", "email"))])
    assert result.args == {
        "note": "pay [IBAN_REDACTED] and mail [EMAIL_REDACTED]",
        "n": ["x [IBAN_REDACTED]"],
    }
    assert result.matches == 3


def test_a_leaf_with_only_harmless_unicode_is_left_alone() -> None:
    text = f"café {_fullwidth('ok')} {_ZWSP}"
    result = redaction_result({"note": text}, [RedactArgs(("iban",))])
    assert result.args == {"note": text}
    assert result.matches == 0


def test_require_match_denies_a_pass_that_changed_nothing() -> None:
    obligation = RedactArgs(("iban",), rule="pii.iban", require_match=True)
    with pytest.raises(ToolHookDenied) as caught:
        redaction_result({"note": "nothing here"}, [obligation])
    assert caught.value.rule == "pii.iban"
    assert "nothing in the arguments matched" in caught.value.reason


def test_require_match_is_per_obligation() -> None:
    met = RedactArgs(("email",), rule="pii.email", require_match=True)
    unmet = RedactArgs(("iban",), rule="pii.iban", require_match=True)
    with pytest.raises(ToolHookDenied) as caught:
        redaction_result({"note": "mail a@x.com"}, [met, unmet])
    assert caught.value.rule == "pii.iban"


def test_require_match_counts_what_an_earlier_obligation_already_masked() -> None:
    first = RedactArgs(("email",), rule="a", require_match=True)
    second = RedactArgs(("email",), rule="b", require_match=True)
    result = redaction_result({"note": "mail a@x.com"}, [first, second])
    assert result.args == {"note": "mail [EMAIL_REDACTED]"}


def test_path_denials_come_before_require_match() -> None:
    obligation = RedactArgs(
        ("iban",), paths=("missing",), rule="pii.iban", require_match=True
    )
    with pytest.raises(ToolHookDenied, match="matches nothing"):
        redaction_result({"note": "x"}, [obligation])


def test_without_require_match_a_pass_that_changed_nothing_still_runs() -> None:
    result = redaction_result({"note": "nothing here"}, [RedactArgs(("iban",))])
    assert result.args == {"note": "nothing here"}
    assert result.matches == 0


def test_require_match_is_keyword_only_and_defaults_off() -> None:
    assert RedactArgs(("iban",)).require_match is False
    with pytest.raises(TypeError):
        RedactArgs(("iban",), (), "", None, True)  # type: ignore[misc]


def _hooks(*decisions: Any) -> ToolHookRegistry:
    registry = ToolHookRegistry()

    async def decide(event: ToolHookEvent) -> list[Any]:
        return list(decisions)

    registry.register("pre", "*", decide)
    return registry


async def test_the_chokepoint_refuses_an_unmet_required_redaction() -> None:
    hooks = _hooks(RedactArgs(("iban",), rule="pii.iban", require_match=True))
    with pytest.raises(ToolHookDenied) as caught:
        await enforce_tool_invocation(
            {"tool_hooks": hooks}, "send", args={"to": "x"}, accepts_rewrite=True
        )
    assert caught.value.rule == "pii.iban"


async def test_the_chokepoint_runs_an_obfuscated_value_masked() -> None:
    hooks = _hooks(RedactArgs(("iban",), rule="pii.iban", require_match=True))
    args = {"to": f"{IBAN[:4]}{_ZWSP}{IBAN[4:]}"}
    final = await enforce_tool_invocation(
        {"tool_hooks": hooks}, "send", args=args, accepts_rewrite=True
    )
    assert final == {"to": "[IBAN_REDACTED]"}
    assert args == {"to": f"{IBAN[:4]}{_ZWSP}{IBAN[4:]}"}
