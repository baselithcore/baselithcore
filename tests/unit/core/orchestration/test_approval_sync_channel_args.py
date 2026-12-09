"""The synchronous approval channel is shown the call's arguments too.

``enforce_approval`` used to hand a ``human_intervention`` channel the tool,
the category and the reason only: a person asked to approve ``send_email`` saw
nothing of what would be sent, while the durable path at least stored a
preview. The request context now carries ``args_preview`` (the redacted, bounded
text of the arguments the call will run with) and ``args_digest`` (the SHA-256
a durable decision is bound to), each only when the caller supplied one, so a
request without arguments is what it always was.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from typing import Any

import pytest

from baselith.core.auth import AgentPrincipal, bind_principal, reset_principal
from baselith.core.orchestration.autonomy import (
    ApprovalPendingError,
    ApprovalRequiredError,
    AutonomyLevel,
    AutonomyPolicy,
    enforce_approval,
)
from baselith.core.orchestration.checkpoint_approval_match import MAX_PREVIEW_CHARS
from baselith.core.orchestration.enforcement import enforce_tool_invocation
from baselith.core.orchestration.hook_views import args_digest

pytestmark = pytest.mark.unit

SUPERVISED = AutonomyPolicy(level=AutonomyLevel.SUPERVISED)
DIGEST = "d" * 64


@contextlib.contextmanager
def acting(principal: AgentPrincipal) -> Iterator[None]:
    """Bind ``principal`` for the body of one test."""
    token = bind_principal(principal)
    try:
        yield
    finally:
        reset_principal(token)


class _Channel:
    def __init__(self, answer: bool = True) -> None:
        self.answer = answer
        self.requests: list[dict[str, Any]] = []

    async def request_approval(
        self, description: str, timeout: int | None = None, context: Any = None
    ) -> bool:
        self.requests.append({"description": description, "context": context})
        return self.answer


async def test_the_context_carries_the_preview_and_the_digest() -> None:
    channel = _Channel()
    await enforce_approval(
        SUPERVISED,
        "destructive",
        "send_email",
        channel,
        args_digest=DIGEST,
        args_preview='{"to":"bob@example.com"}',
    )
    (request,) = channel.requests
    assert request["context"]["args_preview"] == '{"to":"bob@example.com"}'
    assert request["context"]["args_digest"] == DIGEST
    assert request["context"]["tool"] == "send_email"


async def test_the_preview_is_the_arguments_not_the_reason_or_the_requester() -> None:
    channel = _Channel()
    delegation = AgentPrincipal(
        user_id="alice", client_id="agent-7", scopes=frozenset({"reports:read"})
    )
    with acting(delegation):
        await enforce_approval(
            SUPERVISED,
            "destructive",
            "send_email",
            channel,
            args_digest=DIGEST,
            args_preview='{"to":"bob"}',
            force=True,
            reason="[hook r1] outbound mail",
        )
    (request,) = channel.requests
    context = request["context"]
    assert context["args_preview"] == '{"to":"bob"}'
    assert context["reason"] == "[hook r1] outbound mail"
    assert "requested_by" in context


async def test_a_request_without_arguments_is_what_it_was() -> None:
    channel = _Channel()
    await enforce_approval(SUPERVISED, "destructive", "drop_table", channel)
    (request,) = channel.requests
    assert request["context"] == {"tool": "drop_table", "category": "destructive"}


async def test_an_oversized_preview_from_a_caller_is_cut_visibly() -> None:
    channel = _Channel()
    await enforce_approval(
        SUPERVISED,
        "destructive",
        "send_email",
        channel,
        args_digest=DIGEST,
        args_preview="p" * 50_000,
    )
    shown = channel.requests[0]["context"]["args_preview"]
    assert len(shown) <= MAX_PREVIEW_CHARS
    assert "chars omitted" in shown


async def test_a_denial_still_raises_with_the_arguments_shown() -> None:
    channel = _Channel(answer=False)
    with pytest.raises(ApprovalRequiredError):
        await enforce_approval(
            SUPERVISED,
            "destructive",
            "send_email",
            channel,
            args_digest=DIGEST,
            args_preview="{}",
        )
    assert channel.requests[0]["context"]["args_preview"] == "{}"


async def test_the_chokepoint_shows_the_arguments_the_call_will_run_with() -> None:
    """Redacted, post-hook arguments, and the digest of exactly those."""
    from baselith.core.orchestration.hook_decisions import RedactArgs
    from baselith.core.orchestration.hooks import ToolHookRegistry

    async def mask_email(_event: Any) -> Any:
        return RedactArgs(("email",), paths=("to",))

    registry = ToolHookRegistry()
    registry.register("pre", "*", mask_email)
    channel = _Channel()
    args = {"to": "jane@example.com", "body": "hello", "api_key": "sk-" + "a" * 40}
    context = {
        "tool_hooks": registry,
        "autonomy_policy": SUPERVISED,
        "human_intervention": channel,
    }

    rewritten = await enforce_tool_invocation(
        context, "send", "destructive", args=args, accepts_rewrite=True
    )

    (request,) = channel.requests
    shown = json.loads(request["context"]["args_preview"])
    assert shown["body"] == "hello"
    assert "jane" not in request["context"]["args_preview"]
    assert "a" * 40 not in request["context"]["args_preview"]
    assert rewritten is not None
    assert request["context"]["args_digest"] == args_digest(rewritten)


async def test_the_durable_path_is_unchanged_for_a_duck_typed_checkpoint() -> None:
    seen: dict[str, Any] = {}

    class _Checkpoint:
        run_id = "run-1"

        def approval_decision(self, *_a: Any) -> None:
            return None

        async def await_approval(
            self, tool: str, category: str, *bound: str, preview: str | None = None
        ) -> None:
            seen["bound"], seen["preview"] = bound, preview

    with pytest.raises(ApprovalPendingError):
        await enforce_approval(
            SUPERVISED,
            "destructive",
            "send",
            None,
            checkpoint=_Checkpoint(),
            args_digest=DIGEST,
            args_preview='{"a":1}',
        )
    assert seen == {"bound": (DIGEST,), "preview": '{"a":1}'}
