"""The recall of the tool search is measured per language, and may only rise."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

import scripts.run_regression_evals as gate
from scripts.check_eval_baseline import (
    check_eval_baseline,
    count_suites,
    write_baseline,
)
from scripts.tool_search_eval_support import (
    ToolSearchEvalError,
    check_recall,
    load_catalog,
    load_floors,
    load_requests,
    measure,
)

pytestmark = pytest.mark.unit

CORPUS = Path(__file__).resolve().parents[2] / "evals" / "tool_search"


@pytest.fixture
def corpus(tmp_path: Path) -> Path:
    """A copy of the shipped corpus that a test may change."""
    return Path(shutil.copytree(CORPUS, tmp_path / "tool_search"))


def _set_floor(corpus: Path, **found: int) -> None:
    (corpus / "floors.yaml").write_text(yaml.safe_dump({"found": found}))


def _entry(**changes: Any) -> dict[str, Any]:
    entry = {
        "id": "x",
        "language": "en",
        "request": "q",
        "tools": ["gmail__send_email"],
    }
    return {**entry, **changes}


def test_the_floors_are_the_measured_values() -> None:
    measured = measure(CORPUS)
    assert {r.language for r in measured} >= {"en", "it"}
    assert check_recall(measured, load_floors(CORPUS)) == []


def test_the_corpus_is_large_enough_to_tell_finding_from_listing() -> None:
    """Eight of twelve tools returned at random would already look like a recall."""
    tools = {tool.name for tool in load_catalog(CORPUS)}
    requests = load_requests(CORPUS, tools)
    assert len(tools) >= 50
    assert all(len(entries) >= 40 for entries in requests.values())


@pytest.mark.parametrize(("change", "word"), [(1, "fewer"), (-1, "more")])
def test_the_gate_fails_on_a_loss_and_on_a_gain_not_recorded(
    corpus: Path, change: int, word: str, capsys: pytest.CaptureFixture[str]
) -> None:
    floors = load_floors(corpus)
    _set_floor(corpus, **{**floors, "it": floors["it"] + change})
    assert gate.main(["--tool-search", str(corpus)]) == 1
    message = capsys.readouterr().err
    assert "tool search, it" in message and word in message
    assert "gate OK" not in message


def test_the_gate_sees_a_search_that_got_worse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from baselith.core.reasoning.tool_search import ToolCatalog

    monkeypatch.setattr(ToolCatalog, "_alike", lambda self, word: [])
    assert gate.main([]) == 1


def test_the_report_has_the_recall_of_each_language(tmp_path: Path) -> None:
    import json

    report = tmp_path / "report.json"
    assert gate.main(["--report", str(report)]) == 0
    figures = json.loads(report.read_text())["tool_search"]
    for language, floor in load_floors(CORPUS).items():
        assert figures[language]["found"] == floor
        assert figures[language]["recall_at_8"] == round(
            floor / figures[language]["total"], 4
        )


@pytest.mark.parametrize(
    "entries",
    [
        [_entry(tools=["no_such_tool"])],
        [_entry(request="")],
        [_entry()],  # not what the other language asks
        [],
    ],
)
def test_a_corpus_that_proves_nothing_is_refused(
    corpus: Path, entries: list[dict[str, Any]]
) -> None:
    (corpus / "requests_en.yaml").write_text(yaml.safe_dump(entries))
    with pytest.raises(ToolSearchEvalError):
        measure(corpus)
    assert gate.main(["--tool-search", str(corpus)]) == 2


def test_a_language_needs_a_floor_and_a_floor_a_language() -> None:
    measured = measure(CORPUS)
    floors = {"en": load_floors(CORPUS)["en"], "de": 1}
    problems = check_recall(measured, floors)
    assert len(problems) == 2
    assert "no floor" in problems[0] and "de" in problems[1]


def test_a_refreshed_baseline_never_lowers_a_floor(corpus: Path) -> None:
    evals, target = corpus.parent, corpus.parent / "baseline.json"
    _set_floor(corpus, en=10, it=5)
    baseline = write_baseline(evals, target)
    assert baseline["tool_search_found_it"] == 5

    _set_floor(corpus, en=10, it=4)
    assert any("may only rise" in v for v in check_eval_baseline(evals, baseline))
    with pytest.raises(ValueError, match="only rise"):
        write_baseline(evals, target)

    _set_floor(corpus, en=10, it=6)
    assert write_baseline(evals, target)["tool_search_found_it"] == 6
    assert count_suites(evals)["tool_search"] > 100
