"""What a run's checkpoint, events and audit trail say about each call."""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.orchestration import governed_call as governed
from baselith.core.orchestration.autonomy import ApprovalPendingError
from baselith.core.orchestration.checkpoint import (
    Checkpoint,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_scope import bind_checkpoint
from baselith.core.orchestration.contract import ContractViolationError
from baselith.core.orchestration.limits import BudgetExceededError, LoopBudget
from baselith.core.orchestration.run_report import compare_runs, explain_run
from baselith.core.orchestration.step_record import (
    MAX_NOTED_CALLS,
    REFUSAL_CODES,
    STEP_ERROR_CODES,
    adopt_references,
    call_error_code,
    note_references,
    note_rejected_call,
    refusal_code,
    report_refusal,
)
from baselith.core.services.llm.exceptions import LLMProviderError

pytestmark = pytest.mark.unit


async def _manager(
    store: Any | None = None, run_id: str = "run-1", **fields: Any
) -> CheckpointManager:
    store = store or InMemoryCheckpointStore()
    checkpoint = Checkpoint(run_id=run_id, **fields)
    await store.save(checkpoint)
    return CheckpointManager(store, checkpoint, budget=LoopBudget())


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    seen: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "baselith.core.orchestration.run_events.publish_run_event",
        lambda run_id, kind, data=None: seen.append((kind.value, {**(data or {})})),
    )
    return seen


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    class _Logger:
        async def log(self, event_type: Any, **fields: Any) -> None:
            seen.append({"event": event_type.value, **fields["details"]})

    monkeypatch.setattr(
        "baselith.core.observability.audit.get_audit_logger", lambda: _Logger()
    )
    return seen


async def _call(context: dict[str, Any], name: str, outcome: Any) -> Any:
    async def body(_: Any) -> Any:
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return await governed.governed_call(context, name, "read_only", body, args={})


async def test_a_step_says_how_it_ended(events: list[Any]) -> None:
    manager = await _manager()
    context = {"checkpoint": manager}

    async def fine() -> Any:
        return await _call(context, "read", "text")

    async def refusing() -> Any:
        return await _call(context, "read", {"success": False, "error": "no"})

    await manager.run_step("read", {"n": 1}, fine)
    await manager.run_step("read", {"n": 2}, refusing)

    first, second = manager.checkpoint.trajectory
    assert first["outcome"] == "success" and "error_code" not in first
    assert first["duration_ms"] >= 0 and first["at"] > 0
    assert (second["outcome"], second["error_code"]) == ("failure", "tool_failed")
    results = [data for kind, data in events if kind == "tool_result"]
    assert [r["outcome"] for r in results] == ["success", "failure"]
    assert manager.checkpoint.notes == {}, "the step is the call's only record"


async def test_a_step_that_raises_is_told_to_the_feed(events: list[Any]) -> None:
    manager = await _manager()

    async def down() -> None:
        raise LLMProviderError("SECRET")

    with pytest.raises(LLMProviderError):
        await manager.run_step("llm_turn", {}, down, category="llm")

    (call,) = manager.checkpoint.notes["calls"]
    assert (call["outcome"], call["error_code"]) == ("failure", "provider_unavailable")
    (result,) = [data for kind, data in events if kind == "tool_result"]
    assert result["error_code"] == "provider_unavailable"
    assert "SECRET" not in str(manager.checkpoint.notes) + str(events)


async def test_a_replayed_step_is_not_told_twice() -> None:
    store = InMemoryCheckpointStore()
    manager = await _manager(store)

    async def once() -> Any:
        return await _call({"checkpoint": manager}, "read", "text")

    await manager.run_step("read", {}, once)
    loaded = await store.load("run-1")
    assert loaded is not None
    resumed = CheckpointManager(store, loaded)
    record = governed.ToolCallRecord()
    context = {"checkpoint": resumed}
    await governed.gate_call(context, "read", args={}, record=record)
    await resumed.run_step("read", {}, once)
    await record.settle("success", replayed=True)

    assert len(explain_run(resumed.checkpoint)["steps"]) == 1


async def test_a_resumed_run_is_refused_once_per_refusal() -> None:
    store = InMemoryCheckpointStore()
    manager = await _manager(store)
    denied = ContractViolationError("no")
    report_refusal({"checkpoint": manager}, "wipe", "destructive", denied)
    await manager.fail("run_failed")

    loaded = await store.load("run-1")
    assert loaded is not None
    resumed = CheckpointManager(store, loaded)
    for _ in range(2):  # the one already noted, and a new one
        report_refusal({"checkpoint": resumed}, "wipe", "destructive", denied)

    assert [c["error_code"] for c in resumed.checkpoint.notes["calls"]] == [
        "contract_violation",
        "contract_violation",
    ]


async def test_waiting_for_a_reviewer_is_not_a_refusal(events: list[Any]) -> None:
    manager = await _manager()
    pending = ApprovalPendingError("wipe", "destructive", "run-1")

    async def step() -> None:
        code = report_refusal({"checkpoint": manager}, "wipe", "destructive", pending)
        assert code == "approval_pending"
        raise pending

    with pytest.raises(ApprovalPendingError):
        await manager.run_step("crew_member", {}, step)

    assert manager.checkpoint.notes == {}
    assert [kind for kind, _ in events] == ["tool_call"]


async def test_the_audit_trail_names_the_code(audited: list[dict[str, Any]]) -> None:
    class _Denies:
        def check_tool_call(self, name: str) -> None:
            raise ContractViolationError(name)

    manager = await _manager()
    with pytest.raises(ContractViolationError):
        await _call(
            {"checkpoint": manager, "contract_validator": _Denies()}, "wipe", ""
        )
    with pytest.raises(TimeoutError):
        await _call({"checkpoint": manager}, "slow", TimeoutError())
    await _call({"checkpoint": manager}, "read", "text")

    assert [(e["event"], e.get("error_code"), e["run_id"]) for e in audited] == [
        ("tool.blocked", "contract_violation", "run-1"),
        ("tool.invoke", "timeout", "run-1"),
        ("tool.invoke", None, "run-1"),
    ]


async def test_notes_are_bounded_and_say_what_was_left_out() -> None:
    manager = await _manager()
    for index in range(MAX_NOTED_CALLS + 3):
        note_rejected_call({"checkpoint": manager}, f"tool_{index}", "unknown_tool")

    report = explain_run(manager.checkpoint)
    assert len(report["steps"]) == MAX_NOTED_CALLS
    assert report["calls_dropped"] == 3


async def test_a_name_that_is_no_name_is_not_kept() -> None:
    manager = await _manager()
    note_rejected_call(
        {"checkpoint": manager}, "delete the SECRET file!", "unknown_tool"
    )
    assert "SECRET" not in str(manager.checkpoint.notes)


async def test_references_wait_for_the_run_they_belong_to() -> None:
    """A stream recalls memories while its checkpoint opens, maybe inside a run."""
    outer, inner = await _manager(), await _manager(run_id="inner")
    context: dict[str, Any] = {}
    with bind_checkpoint(outer):
        note_references(context, "memories", [("m-1", 0.5)])
    adopt_references(context, inner)

    assert outer.checkpoint.notes == {}
    assert inner.checkpoint.notes["references"] == {
        "memories": [{"id": "m-1", "score": 0.5}]
    }


@pytest.mark.parametrize(
    "exc",
    [
        ApprovalPendingError("t", "destructive", "r"),
        ContractViolationError("t"),
        ValueError("t"),
    ],
)
def test_refusal_codes_are_a_closed_list(exc: Exception) -> None:
    assert refusal_code(exc) in REFUSAL_CODES


@pytest.mark.parametrize(
    ("exc", "tool", "step"),
    [
        (ConnectionError("x"), "tool_failed", "provider_unavailable"),
        (LLMProviderError("x"), "tool_failed", "provider_unavailable"),
        (TimeoutError("x"), "timeout", "timeout"),
        (ValueError("x"), "tool_failed", "step_failed"),
        (
            BudgetExceededError("cap", LoopBudget().snapshot()),
            "budget_exceeded",
            "budget_exceeded",
        ),
    ],
)
def test_a_tool_that_cannot_connect_is_not_the_provider(
    exc: Exception, tool: str, step: str
) -> None:
    assert call_error_code(exc) == tool
    assert call_error_code(exc, default="step_failed") == step
    assert {tool, step} <= STEP_ERROR_CODES


@pytest.mark.parametrize(
    ("error", "code", "detail"),
    [
        ("budget_exceeded: max_cost", "budget_exceeded", "max_cost"),
        ("cancelled", "cancelled", None),
        (
            "provider_unavailable: Oops (HTTP 503)",
            "provider_unavailable",
            "Oops (HTTP 503)",
        ),
        ("run_failed: you asked about SECRET", "run_failed", None),
        ("SECRET text of an older release", "run_failed", None),
        (None, "run_failed", None),
    ],
)
def test_only_text_that_quotes_nobody_is_shown(
    error: str | None, code: str, detail: str | None
) -> None:
    report = explain_run(Checkpoint(run_id="r", status="failed", error=error))
    assert (report["error_code"], report["error_detail"]) == (code, detail)


def test_a_run_of_an_older_release_is_explained_without_guessing() -> None:
    old = Checkpoint.from_dict(
        {
            "run_id": "old",
            "status": "completed",
            "trajectory": [
                {"step": "k", "cursor": 0, "tool": "read", "args": {"q": "SECRET"}}
            ],
        }
    )
    (step,) = explain_run(old)["steps"]
    assert step["tool"] == "read" and step["recorded"] is True
    assert step["outcome"] is None and step["duration_ms"] is None
    assert "SECRET" not in str(step)


def _run(run_id: str, *steps: dict[str, Any], **fields: Any) -> Checkpoint:
    return Checkpoint(run_id=run_id, trajectory=list(steps), **fields)


def _step(tool: str, outcome: str = "success", **args: Any) -> dict[str, Any]:
    return {"tool": tool, "args": args, "outcome": outcome}


@pytest.mark.parametrize(
    ("other", "index", "reason"),
    [
        ([_step("a", q=1), _step("c")], 1, "tool"),
        ([_step("a", q=2), _step("b")], 0, "arguments"),
        ([_step("a", q=1), _step("b", "failure")], 1, "outcome"),
        ([_step("a", q=1)], 1, "length"),
    ],
)
def test_compare_finds_where_two_runs_part(
    other: list[dict[str, Any]], index: int, reason: str
) -> None:
    left = _run("l", _step("a", q=1), _step("b"), query="SECRET", answer="A")
    found = compare_runs(left, _run("r", *other, query="SECRET", answer="B"))
    assert found["first_difference"]["index"] == index
    assert found["first_difference"]["reason"] == reason
    assert found["same_question"] is True and found["same_answer"] is False
    assert "SECRET" not in str(found)
    assert compare_runs(left, left)["first_difference"] is None


async def test_the_react_loop_records_what_it_turned_down_and_what_failed() -> None:
    from baselith.core.reasoning.react import ReActAgent, ToolDefinition

    def read(path: str) -> str:
        return "text"

    def slow(path: str) -> str:
        raise TimeoutError("SECRET")

    manager = await _manager()
    agent = ReActAgent(
        llm_service=object(),
        tools=[
            ToolDefinition("read", read, "d", category="read_only"),
            ToolDefinition("slow", slow, "d", category="read_only"),
        ],
        checkpoint=manager,
    )
    await agent._execute_tool_calls(
        [("made_up", {}), ("read", {"wrong": 1}), ("slow", {"path": "a"})]
    )
    await agent._execute_tool("made_up_too", "")

    assert [
        (s["tool"], s["outcome"], s["error_code"])
        for s in explain_run(manager.checkpoint)["steps"]
    ] == [
        ("made_up", "refused", "unknown_tool"),
        ("read", "refused", "invalid_arguments"),
        ("slow", "failure", "timeout"),
        ("made_up_too", "refused", "unknown_tool"),
    ]
