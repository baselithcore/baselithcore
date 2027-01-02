"""A run is explained and listed the same way whatever store holds it.

Memory, SQLite and, with the real-database opt-in, PostgreSQL: see
``test_checkpoint_store_contract.py``, whose ``open_store`` this reuses.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from baselith.core.orchestration.checkpoint import (
    Checkpoint,
    CheckpointManager,
)
from baselith.core.orchestration.checkpoint_history import fork_run, list_runs
from baselith.core.orchestration.governed_call import governed_call
from baselith.core.orchestration.limits import LoopBudget
from baselith.core.orchestration.run_report import explain_run
from baselith.core.orchestration.step_record import note_references
from tests.unit.core.orchestration.test_checkpoint_store_contract import (
    open_store,  # noqa: F401  (the fixture)
)

pytestmark = [pytest.mark.unit, pytest.mark.contract]


class _Denies:
    def check_tool_call(self, tool_name: str) -> None:
        from baselith.core.orchestration.contract import ContractViolationError

        if tool_name == "wipe":
            raise ContractViolationError("not in the contract: SECRET")


async def _eventful_run(store: Any, run_id: str = "run-1") -> dict[str, Any]:
    """One of everything a run can meet; the context it ran on."""
    checkpoint = Checkpoint(run_id=run_id, tenant_id="acme", query="SECRET question")
    await store.save(checkpoint)
    manager = CheckpointManager(store, checkpoint, budget=LoopBudget())
    context: dict[str, Any] = {
        "checkpoint": manager,
        "contract_validator": _Denies(),
        "tenant_id": "acme",
    }
    note_references(context, "documents", [("doc-7", 0.91234), ("doc-9", None)])

    async def fine(_: Any) -> dict[str, Any]:
        return {"text": "SECRET result"}

    async def broken(_: Any) -> None:
        raise TimeoutError("SECRET timeout")

    async def call(name: str, body: Any) -> Any:
        return await governed_call(context, name, "read_only", body, args={"q": "x"})

    await manager.run_step("read", {"q": "x"}, lambda: call("read", fine))
    with pytest.raises(Exception, match="contract"):
        await call("wipe", fine)
    with pytest.raises(TimeoutError):
        await manager.run_step("slow", {"q": "x"}, lambda: call("slow", broken))
    await call("loose", fine)
    await manager.fail("provider_unavailable: LLMProviderError (HTTP 503)")
    return context


async def test_a_reloaded_run_explains_itself(open_store: Any) -> None:  # noqa: F811
    await _eventful_run(open_store())

    stored = await open_store().load("run-1")
    report = explain_run(stored)

    assert [
        (s["tool"], s["outcome"], s["error_code"], s["recorded"])
        for s in report["steps"]
    ] == [
        ("read", "success", None, True),
        ("wipe", "refused", "contract_violation", False),
        ("slow", "failure", "timeout", False),
        ("loose", "success", None, False),
    ]
    assert report["references"] == {
        "documents": [{"id": "doc-7", "score": 0.9123}, {"id": "doc-9", "score": None}]
    }
    assert report["status"] == "failed"
    assert report["error_code"] == "provider_unavailable"
    assert report["error_detail"] == "LLMProviderError (HTTP 503)"
    assert report["usage"]["tool_calls"] is not None
    assert report["duration_ms"] >= 0
    assert "SECRET" not in str(report)


async def test_a_fork_says_what_it_was_made_from(open_store: Any) -> None:  # noqa: F811
    await _eventful_run(open_store())

    fork = await fork_run(open_store(), "run-1", 2, "fork-1")
    assert fork is not None

    report = explain_run(await open_store().load("fork-1"))
    assert report["forked_from"] == {"run_id": "run-1", "version": 2}
    assert next(row["forked_from"] for row in await list_runs(open_store())) == {
        "run_id": "run-1",
        "version": 2,
    }


async def _save_in_one_instant(store: Any) -> None:
    """Postgres stamps rows with its own clock: give them one stamp there too."""
    from baselith.core.orchestration import checkpoint_postgres

    if isinstance(store, checkpoint_postgres.PostgresCheckpointStore):
        async with checkpoint_postgres.get_async_cursor() as cur:
            await cur.execute(
                "UPDATE agent_checkpoints SET updated_at = "
                "'2027-01-02 03:04:05.678901+00'"
            )


async def test_pages_neither_skip_nor_repeat_a_run(
    open_store: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runs saved in the same instant included: the run id breaks the tie."""
    from baselith.plugins.api_routers.routes import runs as runs_module
    from baselith.plugins.api_routers.routes.admin import verify_credentials

    store = open_store()
    with monkeypatch.context() as frozen:
        frozen.setattr("time.time", lambda: 1_800_000_000.25)
        for index in range(7):
            await store.save(Checkpoint(run_id=f"mine-{index}", tenant_id="acme"))
    await store.save(Checkpoint(run_id="theirs", tenant_id="rival", query="SECRET"))
    await store.save(Checkpoint(run_id="nobodys"))
    await _save_in_one_instant(store)
    monkeypatch.setattr(runs_module, "get_default_checkpoint_store", lambda: store)

    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(runs_module.router)
    app.dependency_overrides[verify_credentials] = lambda: "admin"
    seen: list[str] = []
    cursor: str | None = None
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://t"
    ) as client:
        for _ in range(4):
            query = {"tenant_id": "acme", "limit": "3"}
            if cursor:
                query["cursor"] = cursor
            page = await client.get("/runs", params=query)
            assert page.status_code == 200, page.text
            body = page.json()
            seen += [run["run_id"] for run in body["runs"]]
            cursor = body["next_cursor"]
            if not body["has_more"]:
                break
        other = await client.get("/runs", params={"tenant_id": "rival"})
        unset = await client.get("/runs", params={"tenant_id": "default"})
        theirs = await client.get("/runs/theirs", params={"tenant_id": "acme"})
    assert sorted(seen) == [f"mine-{index}" for index in range(7)]
    assert cursor is None
    assert [run["run_id"] for run in other.json()["runs"]] == ["theirs"]
    assert [run["run_id"] for run in unset.json()["runs"]] == ["nobodys"]
    assert "SECRET" not in other.text
    assert theirs.status_code == 404
