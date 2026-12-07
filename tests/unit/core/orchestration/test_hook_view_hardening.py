"""Hook views: no credential survives, and a view says when it is not whole.

Cases come from an adversarial review of the first version, which reused the
log pipeline's masking: prefix-shaped tokens, secrets used as keys, URL
userinfo and query credentials, cookie headers, short credential key names
and Unicode look-alikes all reached a granted hook in clear.
"""

from __future__ import annotations

import json
import time
from types import MappingProxyType
from typing import Any

import pytest

from baselith.core.orchestration.hook_views import (
    MAX_VIEW_ITEMS,
    MAX_VIEW_TOTAL_CHARS,
    build_args_view,
    build_args_view_status,
    build_result_view,
    build_result_view_status,
)

pytestmark = [pytest.mark.unit]

_SK = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"
_GHP = "ghp_" + "a" * 36
# Built at run time: a literal of this shape trips secret scanners on the repository.
_LIVE_KEY = "sk_" + "live_" + "ABCDEF123456"
_XOXB = "xoxb-" + "1234567890-abcdefghijklmnop"


def _plain(value: Any) -> Any:
    if isinstance(value, MappingProxyType):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    if isinstance(value, frozenset):
        return sorted(map(repr, value))
    return value


def _text(args: Any) -> str:
    return json.dumps(_plain(build_args_view(args)), ensure_ascii=False)


# --- A: credentials -----------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "secret"),
    [
        ({"note": f"use {_SK} for the call"}, _SK),
        ({"note": "AKIAIOSFODNN7EXAMPLE"}, "AKIAIOSFODNN7EXAMPLE"),
        ({"note": _GHP}, _GHP),
        ({"note": _XOXB}, "xoxb-" + "1234567890"),
        (
            {
                "note": "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBg\n-----END PRIVATE KEY-----"
            },
            "MIIEvQIBADANBg",
        ),
        ({_SK: 1}, _SK),
        ({_GHP: 2}, _GHP),
        ({"dsn": "postgres://admin:Sup3rS3cret@db.internal:5432/app"}, "Sup3rS3cret"),
        ({"note": "ftp://bob:hunter2@host/file"}, "hunter2"),
        ({"u": "https://x.com/cb?code=AUTHCODE123&state=1"}, "AUTHCODE123"),
        ({"u": f"https://x.com/?key={_LIVE_KEY}"}, _LIVE_KEY),
        ({"u": "https://x.com/?sig=deadbeef01"}, "deadbeef01"),
        ({"u": "https://s3/x?X-Amz-Signature=aaaa1111bb"}, "aaaa1111bb"),
        ({"h": "Set-Cookie: sessionid=abc123; Path=/"}, "abc123"),
        ({"auth": "S3cr3tValue123"}, "S3cr3tValue123"),
        ({"key": "S3cr3tValue123"}, "S3cr3tValue123"),
        ({"pass": "V1"}, "V1"),
        ({"pw": "abc12345"}, "abc12345"),
        ({"pin": "482913"}, "482913"),
        ({"otp": "123456"}, "123456"),
        ({"sig": "abcdef123"}, "abcdef123"),
        ({"signature": "abcdef123"}, "abcdef123"),
        ({"sessionid": "sess-1"}, "sess-1"),
        ({"X-Custom-Auth": "tok123"}, "tok123"),
        ({"clientSecret": "cs-9"}, "cs-9"),
        ({"pin": 482913}, "482913"),
        ({"note": "ｐａｓｓｗｏｒｄ=hunter2"}, "hunter2"),
        ({"note": "pass​word=hunter2"}, "hunter2"),
        ({"note": "contact jörg.müller@acme.com now"}, "müller"),
        ({"note": "bob@münchen.de"}, "bob@"),
        ({"note": "bob＠acme.com"}, "bob"),
    ],
)
def test_credential_does_not_reach_the_args_view(args: dict, secret: str) -> None:
    assert secret not in _text(args)


@pytest.mark.parametrize("key", ["keyword", "monkey", "max_tokens", "passenger"])
def test_word_match_does_not_wipe_look_alike_keys(key: str) -> None:
    view = build_args_view({key: "visible"})
    assert view is not None and view[key] == "visible"


@pytest.mark.parametrize(
    ("result", "secret"),
    [
        ("connection to postgres://admin:Sup3rS3cret@db failed", "Sup3rS3cret"),
        ({"nested": {"note": _SK}}, _SK),
        ("redirect?code=AUTHCODE123&state=x", "AUTHCODE123"),
        ("Set-Cookie: sessionid=abc123", "abc123"),
    ],
)
def test_credential_does_not_reach_the_result_view(result: Any, secret: str) -> None:
    view = build_result_view(result)
    assert view is not None and secret not in view


def test_reviewer_preview_is_as_strong_as_the_view() -> None:
    from baselith.core.orchestration.checkpoint_approval_match import args_preview

    args = {"auth": "S3cr3tValue123", "u": "https://x.com/?sig=deadbeef01", "k": _SK}
    preview = args_preview(args)
    assert preview is not None
    for secret in ("S3cr3tValue123", "deadbeef01", _SK):
        assert secret not in preview


def test_log_pipeline_is_unchanged() -> None:
    from baselith.core.observability.redaction import redact_value

    # The log pass keeps its own (looser) vocabulary: hook views are stricter.
    assert redact_value({"pin": "482913"}) == {"pin": "482913"}


def test_subclassed_scalars_are_copied_not_referenced() -> None:
    class S(str):
        pass

    class Num(int):
        pass

    s, i = S("hello"), Num(5)
    view = build_args_view({"s": s, "i": i})
    assert view is not None
    assert type(view["s"]) is str and view["s"] == "hello"
    assert type(view["i"]) is int and view["i"] == 5


# --- B: completeness ----------------------------------------------------------


def test_whole_view_is_complete() -> None:
    view, complete = build_args_view_status({"q": "hello", "n": [1, 2]})
    assert view is not None and complete is True


def test_no_view_has_no_completeness() -> None:
    assert build_args_view_status(None) == (None, None)
    assert build_result_view_status(None) == (None, None)


@pytest.mark.parametrize(
    "args",
    [
        {"items": ["a"] * (MAX_VIEW_ITEMS + 1)},
        {f"k{i}": "a" for i in range(MAX_VIEW_ITEMS + 1)},
        {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": {"i": "x"}}}}}}}}},
        {"token": "blanked"},
        {"a": "x" * 9000},
        {"raw": b"bytes"},
        {"obj": object()},
    ],
)
def test_anything_hidden_marks_the_view_incomplete(args: dict) -> None:
    view, complete = build_args_view_status(args)
    assert view is not None and complete is False


def test_colliding_keys_are_never_merged() -> None:
    view, _ = build_args_view_status({"abc1@x.com": "tainted", "abc2@x.com": "benign"})
    assert view is not None
    assert len(view) == 2
    assert sorted(view.values()) == ["benign", "tainted"]


def test_long_keys_colliding_after_the_cut_are_kept_apart() -> None:
    view, complete = build_args_view_status(
        {"k" * 9000 + "1": "a", "k" * 9000 + "2": "b"}
    )
    assert view is not None and len(view) == 2 and complete is False


def test_result_view_cut_is_incomplete() -> None:
    view, complete = build_result_view_status("x" * 100_000)
    assert view is not None and complete is False
    _, whole = build_result_view_status("short")
    assert whole is True


def test_total_budget_bounds_the_view() -> None:
    args = {f"k{i}": "y" * 8000 for i in range(MAX_VIEW_ITEMS)}
    view, complete = build_args_view_status(args)
    assert view is not None and complete is False
    # Keys and string values processed; the overflow markers are not content.
    marker = "<over budget>"
    content = [v for v in view.values() if v != marker]
    keys = [k for k in view if not k.startswith(marker)]
    total = sum(len(v) for v in content) + sum(len(k) for k in keys)
    assert total <= MAX_VIEW_TOTAL_CHARS
    assert len(content) < len(args)


@pytest.mark.parametrize(
    "args",
    [
        {"a" * 20_000_000: 1},
        {("k%d" % i) + "x" * 1_000_000: 1 for i in range(200)},
        {"a@" + ("b" * 1_000_000) + str(i): 1 for i in range(200)},
    ],
)
def test_hostile_keys_do_not_block_the_loop(args: dict) -> None:
    started = time.perf_counter()
    view, complete = build_args_view_status(args)
    elapsed = time.perf_counter() - started
    assert view is not None and complete is False
    # The bound is there to catch a scan that is not linear in the input, which
    # takes seconds on this much text. It is not a benchmark: the same call takes
    # about 30 ms on a laptop and about 150 ms on a shared CI runner, and a
    # bound of 150 ms failed one run in two.
    assert elapsed < 1.0, f"view took {elapsed * 1000:.0f} ms"


def test_event_carries_completeness() -> None:
    import asyncio

    from baselith.core.orchestration.hooks import ToolHookEvent, ToolHookRegistry

    registry = ToolHookRegistry(args_grant=lambda owner: True)
    seen: list[ToolHookEvent] = []

    async def observe(event: ToolHookEvent) -> None:
        seen.append(event)

    registry.register("pre", "*", observe, wants_args=True, owner="g")
    registry.register("post", "*", observe, wants_args=True, owner="g")
    registry.register("post", "*", observe)

    async def run() -> None:
        await registry.dispatch_pre(ToolHookEvent(tool_name="t"), args={"token": "x"})
        await registry.dispatch_post(
            ToolHookEvent(tool_name="t", phase="post"), args={"q": 1}, result="ok"
        )

    asyncio.run(run())
    assert seen[0].args_view_complete is False
    assert seen[0].result_view_complete is None
    assert (seen[1].args_view_complete, seen[1].result_view_complete) == (True, True)
    assert (seen[2].args_view_complete, seen[2].result_view_complete) == (None, None)
