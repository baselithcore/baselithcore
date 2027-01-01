"""The ReAct loop never repeats an effect on a guess."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.idempotency import InMemoryToolLedger
from baselith.core.reasoning.react import ReActAgent, ToolDefinition

EFFECT = "external_side_effect"


def _agent(fn: Any, category: str = EFFECT, **options: Any) -> ReActAgent:
    tool = ToolDefinition(
        name="send", fn=fn, description="s", category=category, **options
    )
    agent = ReActAgent(
        tools=[tool],
        tool_retries=2,
        retry_backoff=0.0,
        autonomy_policy=AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS),
    )
    agent._tool_ledger = InMemoryToolLedger()
    return agent


class _Mailer:
    """Sends the mail, then loses the answer the first time."""

    def __init__(self, exc: BaseException) -> None:
        self.sent = 0
        self._exc = exc

    def __call__(self, to: str = "") -> str:
        self.sent += 1
        if self.sent == 1:
            raise self._exc
        return "delivered"


def _lost_answers() -> list[BaseException]:
    requests = pytest.importorskip("requests")
    return [
        requests.exceptions.ReadTimeout("no answer"),
        ConnectionResetError("reset"),
        TimeoutError(),
        httpx.ReadTimeout("no answer"),
    ]


@pytest.mark.parametrize("position", range(4))
async def test_one_request_sends_one_mail(position: int) -> None:
    mailer = _Mailer(_lost_answers()[position])
    agent = _agent(mailer)
    observation = await agent._execute_tool_call("send", {"to": "a@b"})
    assert mailer.sent == 1
    assert observation.startswith("Error") and "may have taken effect" in observation
    assert [e.status for e in agent._tool_ledger._entries.values()] == ["unknown"]


async def test_asking_again_does_not_send_it_either() -> None:
    mailer = _Mailer(ConnectionResetError("reset"))
    agent = _agent(mailer)
    await agent._execute_tool_call("send", {"to": "a@b"})
    again = await agent._execute_tool_call("send", {"to": "a@b"})
    assert mailer.sent == 1
    assert "unknown" in again
    other = await agent._execute_tool_call("send", {"to": "c@d"})
    assert mailer.sent == 2 and "delivered" in other


@pytest.mark.parametrize("options", [{"category": "read_only"}, {"idempotent": True}])
async def test_what_may_be_repeated_still_is(options: dict[str, Any]) -> None:
    mailer = _Mailer(ConnectionResetError("reset"))
    agent = _agent(mailer, **options)
    observation = await agent._execute_tool_call("send", {"to": "a@b"})
    assert mailer.sent == 2 and "delivered" in observation


async def test_a_call_that_reported_its_failure_can_be_made_again() -> None:
    mailer = _Mailer(ValueError("no such mailbox"))
    agent = _agent(mailer)
    first = await agent._execute_tool_call("send", {"to": "a@b"})
    assert "may have taken effect" not in first
    assert "delivered" in await agent._execute_tool_call("send", {"to": "a@b"})


async def test_what_the_loop_returns_is_plain_text() -> None:
    """The checkpoint copies and encodes it; a subclass would travel with it."""
    agent = _agent(lambda to="": "ok", category="read_only")
    assert type(await agent._execute_tool_call("send", {})) is str
    agent = _agent(lambda to="": "ok")
    assert type(await agent._execute_tool_call("send", {})) is str
