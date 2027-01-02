"""``baselith runs``: list, show and compare, on a real SQLite store."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from baselith.core.cli.commands import runs as command
from baselith.core.orchestration.checkpoint import Checkpoint, CheckpointManager
from baselith.core.orchestration.checkpoint_sqlite import SQLiteCheckpointStore

pytestmark = [pytest.mark.unit]


async def _seed(store: SQLiteCheckpointStore) -> None:
    for run_id, tool, tenant in (("one", "read", "acme"), ("two", "write", "rival")):
        checkpoint = Checkpoint(run_id=run_id, tenant_id=tenant, query="SECRET")
        await store.save(checkpoint)
        manager = CheckpointManager(store, checkpoint)

        async def step() -> str:
            return "SECRET"

        await manager.run_step(tool, {"q": "SECRET"}, step)
        await manager.fail("budget_exceeded: max_cost")


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    path = tmp_path / "runs.db"
    asyncio.run(_seed(SQLiteCheckpointStore(path)))
    monkeypatch.setattr(command, "_store", lambda: SQLiteCheckpointStore(path))


def test_list_is_filtered_and_shows_no_question(store: Any, capsys: Any) -> None:
    assert command.run_runs("list", {}, json_output=True) == 0
    assert {row["run_id"] for row in json.loads(capsys.readouterr().out)} == {
        "one",
        "two",
    }
    assert command.run_runs("list", {"tenant": "acme"}, json_output=True) == 0
    out = capsys.readouterr().out
    (row,) = json.loads(out)
    assert (row["run_id"], row["error_code"]) == ("one", "budget_exceeded")
    assert "SECRET" not in out


@pytest.mark.parametrize("as_json", [True, False])
def test_show_says_why_it_stopped(store: Any, capsys: Any, as_json: bool) -> None:
    assert command.run_runs("show", {"run_id": "one"}, json_output=as_json) == 0
    out = capsys.readouterr().out
    assert "budget_exceeded" in out and "max_cost" in out and "read" in out
    assert "SECRET" not in out


@pytest.mark.parametrize("as_json", [True, False])
def test_compare_says_where_they_part(store: Any, capsys: Any, as_json: bool) -> None:
    options = {"run_id": "one", "other_run_id": "two"}
    assert command.run_runs("compare", options, json_output=as_json) == 0
    out = capsys.readouterr().out
    assert "read" in out and "write" in out and "tool" in out
    assert "SECRET" not in out


@pytest.mark.parametrize("name", ["show", "compare"])
def test_an_unknown_run_is_an_error(store: Any, capsys: Any, name: str) -> None:
    options = {"run_id": "one" if name == "compare" else "nope", "other_run_id": "nope"}
    assert command.run_runs(name, options, json_output=True) == 1
    assert "nope" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("backend", [None, "memory"])
def test_runs_in_the_servers_memory_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, backend: str | None
) -> None:
    monkeypatch.setattr(
        "baselith.core.orchestration.checkpoint_factory.resolved_checkpoint_backend",
        lambda: backend,
    )
    assert command.run_runs("list", {}, json_output=True) == 1
    assert "memory" in json.loads(capsys.readouterr().out)["error"]


def test_the_parser_takes_the_three_commands() -> None:
    parser = argparse.ArgumentParser()
    command.register_parser(parser.add_subparsers(), argparse.HelpFormatter)
    parsed = parser.parse_args(["runs", "compare", "a", "b"])
    assert (parsed.runs_command, parsed.run_id, parsed.other_run_id) == (
        "compare",
        "a",
        "b",
    )
