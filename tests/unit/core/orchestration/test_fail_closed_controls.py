"""What happens when a control cannot answer is the operator's choice.

The tool ledger, content moderation and the tenant's dollar budget each depend on
a service. Out of reach, they let the work go on, which is the default; a
deployment may choose that the work stops instead, and ``enterprise-secure`` does.
Both halves are held here, for each.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from baselith.core.agent import Agent
from baselith.core.config.quotas import QuotaConfig
from baselith.core.guardrails import moderation
from baselith.core.guardrails.input_guard import InputGuard
from baselith.core.orchestration import guard_pipeline
from baselith.core.orchestration.guard_pipeline import (
    guard_input_async,
    guard_output_async,
)
from baselith.core.orchestration.idempotency import (
    InMemoryToolLedger,
    ToolLedgerUnavailable,
)
from baselith.core.orchestration.run_failure import (
    ERROR_CODE_KEY,
    PROVIDER_UNAVAILABLE,
    failure_code,
)
from baselith.core.orchestration.stream_guard import (
    ModerationUnavailableError,
    moderate_stream,
)
from baselith.core.orchestration.tool_effects import claim_effect, refusal_for
from baselith.core.quotas import QuotaManager, enforce_tenant_cost_budget
from baselith.core.quotas.cost_enforcement import CostBudgetUnavailableError
from baselith.core.quotas.store import InMemoryQuotaStore
from baselith.core.reasoning.react import ToolDefinition
from tests.unit.core.orchestration._run_policy_support import (
    FULL,
    SECURE,
    clean_levels,
    deployment,
)
from tests.unit.core.orchestration._tool_surfaces import _model

pytestmark = pytest.mark.unit

RUN = {"run_id": "r1", "tool": "charge", "args": {"amount": 1}, "occurrence": 0}


@pytest.fixture(autouse=True)
def _levels(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("BASELITH_ORCHESTRATOR_GUARDRAILS", raising=False)
    monkeypatch.delenv("BASELITH_MODERATION_PROVIDER", raising=False)
    with clean_levels():
        yield


def _closed(control: str) -> Any:
    """The setting of one control alone: no profile is needed to choose it."""
    return deployment(**{f"{control}_on_error": "closed"})


class _DeadLedger(InMemoryToolLedger):
    async def begin(self, *_args: Any, **_kwargs: Any) -> Any:
        raise ConnectionError("redis is down")


class TestToolLedger:
    async def test_open_makes_the_call_unrecorded(self) -> None:
        claim = await claim_effect(_DeadLedger(), **RUN)
        assert claim.held is None and not claim.key

    @pytest.mark.parametrize("profile", ["default", SECURE])
    async def test_closed_does_not_make_it(self, profile: str) -> None:
        with deployment(SECURE) if profile == SECURE else _closed("tool_ledger"):
            claim = await claim_effect(_DeadLedger(), **RUN)
        assert claim.held is not None
        refusal = refusal_for("charge", claim.held, claim.key)
        assert isinstance(refusal, ToolLedgerUnavailable)

    async def test_a_tool_that_is_safe_to_repeat_still_runs(self) -> None:
        with _closed("tool_ledger"):
            claim = await claim_effect(_DeadLedger(), **RUN, idempotent=True)
        assert claim.held is None

    async def test_the_agent_is_told_and_the_tool_does_not_run(self) -> None:
        ran: list[str] = []

        def act() -> str:
            """Act."""
            ran.append("act")
            return "done"

        tool = ToolDefinition(name="act", fn=act, description="d", category="mutating")

        async def ask(run_id: str) -> Any:
            model = _model("act")
            agent = Agent(
                tools=[tool],
                llm_service=model,
                tool_ledger=_DeadLedger(),
                autonomy_policy=FULL,
            )
            await agent.run("q", run_id=run_id)
            return model.generate_messages.await_args.args[0][-1].content[0]

        assert (await ask("run-1")).is_error is False
        assert ran == ["act"]
        with _closed("tool_ledger"):
            refused = await ask("run-2")
        assert ran == ["act"]
        assert refused.is_error is True and "act" in refused.content

    def test_closed_does_not_settle_for_a_lesser_ledger(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``auto`` falls back to this process's memory when Postgres fails."""
        from baselith.core.orchestration import ledger_factory

        def broken() -> Any:
            raise ImportError("no driver")

        monkeypatch.setattr(ledger_factory, "_postgres_enabled", lambda: True)
        monkeypatch.setattr(
            "baselith.core.orchestration.idempotency_postgres.PostgresToolLedger",
            broken,
        )
        for closed in ("open", "closed"):
            ledger_factory.reset_tool_ledger()
            with deployment(tool_ledger="auto", tool_ledger_on_error=closed):
                if closed == "open":
                    assert ledger_factory.get_tool_ledger() is not None
                else:
                    with pytest.raises(ledger_factory.DurableLedgerUnavailable):
                        ledger_factory.get_tool_ledger()


@pytest.fixture
def dead_moderator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BASELITH_MODERATION_PROVIDER", "openai")
    dead = SimpleNamespace(
        moderate=AsyncMock(side_effect=ConnectionError("no route")), name="dead"
    )
    monkeypatch.setattr(moderation, "get_moderator", lambda: dead)
    monkeypatch.setattr(guard_pipeline, "_output_moderation_enabled", lambda: True)
    monkeypatch.setattr(
        "baselith.core.orchestration.stream_guard._output_moderation_active",
        lambda: True,
    )


@pytest.fixture
def no_moderator(monkeypatch: pytest.MonkeyPatch) -> None:
    """Asked for, and impossible to build: a provider without its key."""
    monkeypatch.setenv("BASELITH_MODERATION_PROVIDER", "openai")
    monkeypatch.setattr(moderation, "get_moderator", lambda: None)
    monkeypatch.setattr(guard_pipeline, "_output_moderation_enabled", lambda: True)
    monkeypatch.setattr(
        "baselith.core.orchestration.stream_guard._output_moderation_active",
        lambda: True,
    )


async def _chunks() -> AsyncIterator[str]:
    yield "something "
    yield "unchecked. "


@pytest.mark.parametrize("outage", ["dead_moderator", "no_moderator"])
class TestModeration:
    @pytest.fixture(autouse=True)
    def _outage(self, outage: str, request: pytest.FixtureRequest) -> None:
        request.getfixturevalue(outage)

    async def test_open_serves_the_request(self) -> None:
        assert await guard_input_async("hello") is None
        result = await guard_output_async({"response": "fine"})
        assert result["response"] == "fine" and "error" not in result
        assert "".join([c async for c in moderate_stream(_chunks(), interval=1)]) == (
            "something unchecked. "
        )

    @pytest.mark.parametrize("profile", ["default", SECURE])
    async def test_closed_refuses_the_question(self, profile: str) -> None:
        with deployment(SECURE) if profile == SECURE else _closed("moderation"):
            blocked = await guard_input_async("hello")
        assert blocked is not None
        assert blocked["intent"] == "moderation_unavailable"
        assert blocked[ERROR_CODE_KEY] == PROVIDER_UNAVAILABLE

    async def test_closed_withholds_the_answer(self) -> None:
        with _closed("moderation"):
            result = await guard_output_async({"response": "unchecked words"})
        assert "unchecked words" not in result["response"]
        assert result["error"] is True
        assert result[ERROR_CODE_KEY] == PROVIDER_UNAVAILABLE

    async def test_closed_ends_the_stream_before_the_text(self) -> None:
        seen: list[str] = []
        with _closed("moderation"), pytest.raises(ModerationUnavailableError):
            async for chunk in moderate_stream(_chunks(), interval=1):
                seen.append(chunk)
        assert seen == []


class TestNothingLeavesUnchecked:
    """A short answer, and the end of a long one, never reach the interval."""

    @pytest.fixture(autouse=True)
    def _moderator(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _judge(text: str) -> Any:
            return SimpleNamespace(flagged="BAD" in text, provider="p", categories={})

        judge = SimpleNamespace(moderate=AsyncMock(side_effect=_judge))
        monkeypatch.setattr(moderation, "get_moderator", lambda: judge)
        monkeypatch.setattr(
            "baselith.core.orchestration.stream_guard._output_moderation_active",
            lambda: True,
        )
        self.judge = judge

    @staticmethod
    async def _stream(*chunks: str) -> str:
        async def _source() -> AsyncIterator[str]:
            for chunk in chunks:
                yield chunk

        return "".join([c async for c in moderate_stream(_source(), interval=10)])

    @pytest.mark.parametrize("before", [(), ("a" * 10, "b" * 10)])
    async def test_closed_checks_the_end_of_the_answer(
        self, before: tuple[str, ...]
    ) -> None:
        with _closed("moderation"):
            text = await self._stream(*before, "a BAD")
        assert text.startswith("".join(before))
        assert "BAD" not in text and "blocked" in text

    async def test_closed_delivers_a_clean_answer_whole(self) -> None:
        with _closed("moderation"):
            assert await self._stream("a" * 7, "b" * 7, "c") == "a" * 7 + "b" * 7 + "c"

    async def test_open_spends_no_call_on_a_short_answer(self) -> None:
        assert await self._stream("a BAD") == "a BAD"
        self.judge.moderate.assert_not_awaited()


async def test_no_moderation_asked_for_is_no_outage() -> None:
    with _closed("moderation"):
        assert await guard_input_async("hello") is None
        assert (await guard_output_async({"response": "fine"}))["response"] == "fine"


async def test_an_input_taxonomy_that_cannot_answer_follows_the_same_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guard = InputGuard()
    dead = SimpleNamespace(
        generate_response=AsyncMock(side_effect=ConnectionError("down"))
    )
    monkeypatch.setattr("baselith.core.services.llm.get_llm_service", lambda: dead)
    monkeypatch.setattr(guard_pipeline, "_taxonomy_enabled", lambda: True)
    monkeypatch.setattr(guard_pipeline, "get_input_guard", lambda: guard)
    monkeypatch.setattr(guard_pipeline, "_guards", lambda: (guard, None))

    assert await guard_input_async("hello") is None
    with _closed("moderation"):
        blocked = await guard_input_async("hello")
    assert blocked is not None and blocked[ERROR_CODE_KEY] == PROVIDER_UNAVAILABLE


class TestTenantBudget:
    @pytest.fixture
    def manager(self, monkeypatch: pytest.MonkeyPatch) -> QuotaManager:
        manager = QuotaManager(
            config=QuotaConfig(
                QUOTAS_ENABLED=True,
                QUOTA_BACKEND="memory",
                QUOTA_TENANT_DAILY_COST_USD=1.00,
            ),
            store=InMemoryQuotaStore(),
        )
        monkeypatch.setattr(
            manager,
            "check_tenant_cost_budget",
            AsyncMock(side_effect=ConnectionError("redis is down")),
        )
        return manager

    async def test_open_makes_the_model_call(self, manager: QuotaManager) -> None:
        await enforce_tenant_cost_budget(manager=manager)

    @pytest.mark.parametrize("profile", ["default", SECURE])
    async def test_closed_refuses_it(self, manager: QuotaManager, profile: str) -> None:
        with deployment(SECURE) if profile == SECURE else _closed("tenant_budget"):
            with pytest.raises(CostBudgetUnavailableError) as caught:
                await enforce_tenant_cost_budget(manager=manager)
        assert failure_code(caught.value) == PROVIDER_UNAVAILABLE


def test_an_agent_with_no_ledger_to_be_had_follows_the_same_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken() -> Any:
        raise OSError("no ledger")

    monkeypatch.setattr(
        "baselith.core.orchestration.ledger_factory.get_tool_ledger", broken
    )
    assert Agent(tools=[], llm_service=_model("act"))._ledger() is None
    with _closed("tool_ledger"), pytest.raises(OSError):
        Agent(tools=[], llm_service=_model("act"))._ledger()
