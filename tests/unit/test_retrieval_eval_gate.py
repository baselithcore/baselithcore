"""The deterministic retrieval eval gate (``scripts/run_retrieval_evals.py``).

The gate pins retrieval *logic* with a stand-in embedder. These tests say what
that is worth: the shipped corpus passes, a run is reproducible, and each piece
of logic the gate claims to pin makes it fail when it is degraded.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import scripts.retrieval_eval_support as support
import scripts.run_retrieval_evals as gate
from baselith.core.memory import hybrid_search
from baselith.core.orchestration.handlers.retrieval_policy import FloorOutcome

REPO_ROOT = Path(__file__).resolve().parents[2]
RETRIEVAL_DIR = REPO_ROOT / "evals" / "retrieval"


def _inputs() -> tuple[list[Any], list[Any], support.Settings, dict[str, Any]]:
    corpus = support.load_corpus(RETRIEVAL_DIR)
    queries = support.load_queries(RETRIEVAL_DIR, {d["doc_id"] for d in corpus})
    settings, floors = support.load_floors(RETRIEVAL_DIR)
    return corpus, queries, settings, floors


def _violations() -> list[str]:
    corpus, queries, settings, floors = _inputs()
    report = support.evaluate(corpus, queries, settings, support.HashingEmbedder())
    return support.check_floors(report, floors)


class TestTheShippedCorpus:
    def test_the_cli_gate_exits_zero(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert gate.main([]) == 0
        assert "all floors met" in capsys.readouterr().out

    def test_a_run_is_reproducible(self) -> None:
        corpus, queries, settings, _ = _inputs()

        first = support.evaluate(corpus, queries, settings, support.HashingEmbedder())
        second = support.evaluate(corpus, queries, settings, support.HashingEmbedder())

        assert first == second

    def test_the_numbers_do_not_depend_on_the_interpreter_hash_seed(self) -> None:
        def run(seed: str) -> str:
            result = subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "run_retrieval_evals.py")],
                capture_output=True,
                text=True,
                cwd=REPO_ROOT,
                env={**os.environ, "PYTHONHASHSEED": seed},
                check=True,
            )
            return result.stdout

        assert run("1") == run("4242")

    def test_condensation_is_measured_not_assumed(self) -> None:
        corpus, queries, settings, _ = _inputs()

        report = support.evaluate(corpus, queries, settings, support.HashingEmbedder())

        assert report["condensation_gain"]["followup.recall_at_5"] > 0
        assert report["condensation_gain"]["followup.mrr"] > 0

    def test_the_two_legs_each_win_where_they_should(self) -> None:
        corpus, queries, settings, _ = _inputs()

        report = support.evaluate(corpus, queries, settings, support.HashingEmbedder())

        # keyword leg: identifiers; vector leg: paraphrases that share stems
        assert report["hybrid"]["lexical.mrr"] > report["dense"]["lexical.mrr"]
        assert report["dense"]["semantic.mrr"] > report["hybrid"]["semantic.mrr"]


class TestDegradedLogicFailsTheGate:
    """Each case breaks one piece of logic the gate says it pins."""

    def test_the_unbroken_pipeline_has_no_violations(self) -> None:
        assert _violations() == []

    def test_a_tokenizer_that_loses_digits(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            hybrid_search, "_tokenize", lambda t: re.findall(r"[a-z]+", t.lower())
        )

        assert any("lexical" in v for v in _violations())

    def test_a_keyword_leg_that_is_weighted_out_of_the_fusion(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = support.HybridSearcher
        monkeypatch.setattr(support, "HybridSearcher", lambda: real(bm25_weight=0.0))

        assert any("hybrid.lexical" in v for v in _violations())

    def test_a_vector_leg_that_is_weighted_out_of_the_fusion(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = support.HybridSearcher
        monkeypatch.setattr(support, "HybridSearcher", lambda: real(dense_weight=0.0))

        assert any("hybrid.semantic" in v for v in _violations())

    def test_a_relevance_floor_that_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            support, "apply_relevance_floor", lambda r, f: FloorOutcome(r, 0, 0)
        )

        assert any("abstain_rate" in v for v in _violations())

    def test_a_relevance_floor_that_keeps_the_wrong_side(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            support,
            "apply_relevance_floor",
            lambda r, f: FloorOutcome([x for x in r if x.score < f], 0, 0),
        )

        assert any("recommended.all.recall" in v for v in _violations())

    def test_condensation_that_does_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            support, "condense_query", lambda query, history, **kw: query
        )

        assert any("condensation_gain" in v for v in _violations())

    def test_a_chunker_that_loses_the_tail_of_a_document(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            support, "chunk_text", lambda text, size, overlap: [text[:150]]
        )

        assert any("semantic" in v for v in _violations())


class TestFloorsAreEnforced:
    def test_a_metric_below_its_floor_is_a_violation(self) -> None:
        report = {"hybrid": {"all.mrr": 0.70}}

        problems = support.check_floors(report, {"hybrid": {"all.mrr": 0.80}})

        assert len(problems) == 1
        assert "hybrid.all.mrr" in problems[0]

    def test_a_metric_at_its_floor_passes(self) -> None:
        assert (
            support.check_floors(
                {"hybrid": {"all.mrr": 0.8}}, {"hybrid": {"all.mrr": 0.8}}
            )
            == []
        )

    def test_a_floor_for_something_that_is_not_measured_fails(self) -> None:
        assert support.check_floors({"hybrid": {}}, {"hybrid": {"all.mrr": 0.1}}) == [
            "hybrid.all.mrr: not measured"
        ]
        assert support.check_floors({}, {"ghost": {"all.mrr": 0.1}}) == [
            "ghost.all.mrr: not measured"
        ]

    def test_the_cli_exits_one_when_a_floor_is_raised_past_reach(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        for name in ("corpus.yaml", "queries.yaml"):
            (tmp_path / name).write_text((RETRIEVAL_DIR / name).read_text())
        floors = (RETRIEVAL_DIR / "floors.yaml").read_text()
        (tmp_path / "floors.yaml").write_text(
            floors.replace("all.mrr: 0.83", "all.mrr: 0.999", 1)
        )

        assert gate.main(["--dir", str(tmp_path)]) == 1
        assert "below floor" in capsys.readouterr().err

    def test_an_unknown_pipeline_in_the_floors_file_is_a_load_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        for name in ("corpus.yaml", "queries.yaml"):
            (tmp_path / name).write_text((RETRIEVAL_DIR / name).read_text())
        (tmp_path / "floors.yaml").write_text(
            "settings: {chunk_size: 300, chunk_overlap: 60, relevance_floor: 0.1,"
            " condensation_max_words: 12}\nfloors: {typo: {all.mrr: 0.1}}\n"
        )

        assert gate.main(["--dir", str(tmp_path)]) == 2
        assert "unknown pipeline" in capsys.readouterr().err


class TestJsonReport:
    def test_the_report_is_written_and_matches_the_run(self, tmp_path: Path) -> None:
        import json

        target = tmp_path / "report.json"

        assert gate.main(["--report", str(target)]) == 0

        report = json.loads(target.read_text())
        corpus, queries, settings, _ = _inputs()
        expected = support.evaluate(
            corpus, queries, settings, support.HashingEmbedder()
        )
        assert set(report) == {*support.PIPELINES, "condensation_gain"}
        assert report == expected  # JSON round-trips a float exactly
