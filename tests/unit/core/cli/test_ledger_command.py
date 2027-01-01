"""``baselith ledger``: the calls nobody knows the outcome of, and settling them."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from baselith.core.cli.commands import ledger as command
from baselith.core.config.orchestration import OrchestrationConfig
from baselith.core.orchestration.idempotency_postgres import UnresolvedCall

pytestmark = [pytest.mark.unit]

CHARGE = "aaaaaaaa" + "1" * 56
MAIL = "bbbbbbbb" + "2" * 56


def _call(key: str, tool: str, status: str = "unknown") -> UnresolvedCall:
    return UnresolvedCall(
        key=key,
        run_id="run-1",
        tool=tool,
        tenant_id="acme",
        status=status,
        error="ReadTimeout: no answer",
        created_at=time.time() - 90,
    )


class _Ledger:
    def __init__(self) -> None:
        self.rows = {
            CHARGE: _call(CHARGE, "charge"),
            MAIL: _call(MAIL, "mail", "in_flight"),
        }
        self.asked: dict[str, Any] = {}
        self.resolved: dict[str, Any] = {}

    async def list_unresolved(self, **filters: Any) -> list[UnresolvedCall]:
        self.asked = filters
        statuses = filters.get("statuses") or ("unknown", "in_flight")
        return [row for row in self.rows.values() if row.status in statuses]

    async def resolve(self, key: str, **outcome: Any) -> UnresolvedCall | None:
        row = self.rows.pop(key, None)
        if row is None:
            return None
        self.resolved = {"key": key, **outcome}
        return _call(key, row.tool, "completed" if outcome["happened"] else "failed")


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Ledger:
    fake = _Ledger()
    monkeypatch.setattr(command, "_ledger", lambda: fake)
    return fake


def _json(capsys: pytest.CaptureFixture[str]) -> Any:
    return json.loads(capsys.readouterr().out)


def test_list_says_which_call_and_why(
    store: _Ledger, capsys: pytest.CaptureFixture[str]
) -> None:
    assert command.run_ledger("list", {"run": "run-1"}, json_output=True) == 0
    rows = _json(capsys)
    assert [row["tool"] for row in rows] == ["charge", "mail"]
    assert rows[0]["reason"] == "ReadTimeout: no answer"
    assert rows[0]["age_seconds"] >= 90
    assert store.asked["run_id"] == "run-1"

    assert command.run_ledger("list", {"status": "unknown"}) == 0
    shown = capsys.readouterr().out
    assert "charge" in shown and CHARGE in shown.replace("\n", "")
    assert "mail" not in shown


@pytest.mark.parametrize(
    ("raw", "kept"),
    [('{"receipt": 7}', {"receipt": 7}), ("receipt 7", "receipt 7")],
)
def test_it_happened_keeps_the_result(
    store: _Ledger, capsys: pytest.CaptureFixture[str], raw: str, kept: Any
) -> None:
    options = {"key": CHARGE[:8], "happened": True, "result": raw, "note": "seen"}
    assert command.run_ledger("resolve", options, json_output=True) == 0
    assert _json(capsys)["status"] == "completed"
    assert store.resolved["result"] == kept
    assert store.resolved["note"].startswith("seen (cli:")


def test_it_happened_without_a_result_still_answers_the_model(store: _Ledger) -> None:
    options = {"key": CHARGE, "happened": True}
    assert command.run_ledger("resolve", options) == 0
    assert "confirmed" in store.resolved["result"]


def test_it_did_not_happen_frees_the_call(
    store: _Ledger, capsys: pytest.CaptureFixture[str]
) -> None:
    options = {"key": CHARGE, "did_not_happen": True}
    assert command.run_ledger("resolve", options, json_output=True) == 0
    assert _json(capsys)["status"] == "failed"
    assert store.resolved["happened"] is False


@pytest.mark.parametrize(
    "options",
    [
        {"key": "aaaa", "happened": True},
        {"key": "cccccccc", "happened": True},
        {"key": CHARGE, "did_not_happen": True, "result": "x"},
    ],
    ids=["too-short", "no-such-key", "result-of-nothing"],
)
def test_a_wrong_request_changes_nothing(
    store: _Ledger, capsys: pytest.CaptureFixture[str], options: dict[str, Any]
) -> None:
    assert command.run_ledger("resolve", options, json_output=True) == 1
    assert _json(capsys)["error"]
    assert store.resolved == {}


def test_an_ambiguous_prefix_is_refused(
    store: _Ledger, capsys: pytest.CaptureFixture[str]
) -> None:
    twin = CHARGE[:8] + "9" * 56
    store.rows[twin] = _call(twin, "charge")
    options = {"key": CHARGE[:8], "happened": True}
    assert command.run_ledger("resolve", options, json_output=True) == 1
    assert "2 unresolved calls" in _json(capsys)["error"]
    assert store.resolved == {}


@pytest.mark.parametrize("backend", ["off", "memory"])
def test_no_durable_ledger_is_said_plainly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], backend: str
) -> None:
    monkeypatch.setattr(
        "baselith.core.config.orchestration.get_orchestration_config",
        lambda: OrchestrationConfig(tool_ledger=backend),
    )
    assert command.run_ledger("list", {}, json_output=True) == 1
    assert "no durable tool ledger" in _json(capsys)["error"]


def test_the_answer_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    import argparse

    parser = argparse.ArgumentParser()
    command.register_parser(parser.add_subparsers(), argparse.HelpFormatter)
    parsed = parser.parse_args(["ledger", "resolve", CHARGE, "--did-not-happen"])
    assert parsed.did_not_happen and not parsed.happened
    with pytest.raises(SystemExit):
        parser.parse_args(["ledger", "resolve", CHARGE])
    with pytest.raises(SystemExit):
        parser.parse_args(
            ["ledger", "resolve", CHARGE, "--happened", "--did-not-happen"]
        )
