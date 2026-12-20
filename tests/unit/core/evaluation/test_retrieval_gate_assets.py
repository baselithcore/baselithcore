"""Guard for the checked-in retrieval corpus (``evals/retrieval/``) and its stand-ins.

The corpus must stay wide enough to mean something (every kind of query, both
languages, near-duplicate distractors), its loaders must refuse a malformed
file, the stand-in embedder must be reproducible, and the history the harness
feeds condensation must be the format the chat service really produces.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

import scripts.retrieval_eval_support as support
import scripts.run_retrieval_evals as gate
from baselith.core.services.chat.utils.history import ChatHistoryManager

REPO_ROOT = Path(__file__).resolve().parents[4]
DIRECTORY = REPO_ROOT / "evals" / "retrieval"


@pytest.fixture(scope="module")
def corpus() -> list[dict[str, str]]:
    return support.load_corpus(DIRECTORY)


@pytest.fixture(scope="module")
def queries(corpus: list[dict[str, str]]) -> list[dict[str, Any]]:
    return support.load_queries(DIRECTORY, {d["doc_id"] for d in corpus})


class TestTheCorpusIsWideEnough:
    def test_every_kind_of_query_is_there_in_number(
        self, queries: list[dict[str, Any]]
    ) -> None:
        by_kind = {k: sum(1 for q in queries if q["kind"] == k) for k in support.KINDS}

        assert by_kind["lexical"] >= 8
        assert by_kind["semantic"] >= 8
        assert by_kind["followup"] >= 6
        assert by_kind["offtopic"] >= 3

    def test_the_corpus_is_bilingual(self, corpus: list[dict[str, str]]) -> None:
        italian = [d for d in corpus if d["doc_id"].startswith("it-")]

        assert len(italian) >= 4
        assert len(corpus) - len(italian) >= 8

    def test_a_follow_up_is_short_enough_to_be_condensed(
        self, queries: list[dict[str, Any]]
    ) -> None:
        settings, _ = support.load_floors(DIRECTORY)

        for q in queries:
            if q["kind"] == "followup":
                assert len(q["query"].split()) <= settings.condensation_max_words

    def test_some_documents_are_split_into_several_chunks(
        self, corpus: list[dict[str, str]]
    ) -> None:
        settings, _ = support.load_floors(DIRECTORY)

        chunks = support.build_chunks(corpus, settings)

        assert len(chunks) > len(corpus)

    def test_the_corpus_has_near_duplicate_distractors(
        self, corpus: list[dict[str, str]]
    ) -> None:
        ids = {d["doc_id"] for d in corpus}

        assert {"err-4417", "err-4471", "err-4147"} <= ids


class TestLoadersRefuseMalformedFiles:
    @staticmethod
    def _dir(tmp_path: Path, **files: str) -> Path:
        for name, text in files.items():
            (tmp_path / f"{name}.yaml").write_text(text)
        return tmp_path

    def test_a_duplicate_document_id(self, tmp_path: Path) -> None:
        directory = self._dir(
            tmp_path, corpus="- {doc_id: a, text: x}\n- {doc_id: a, text: y}\n"
        )

        with pytest.raises(support.RetrievalEvalError, match="unique doc_id"):
            support.load_corpus(directory)

    def test_a_document_without_text(self, tmp_path: Path) -> None:
        directory = self._dir(tmp_path, corpus="- {doc_id: a, text: '  '}\n")

        with pytest.raises(support.RetrievalEvalError, match="non-empty text"):
            support.load_corpus(directory)

    @pytest.mark.parametrize(
        ("entry", "message"),
        [
            (
                "{query_id: q, kind: lexical, query: x, relevant: [ghost]}",
                "not in the corpus",
            ),
            (
                "{query_id: q, kind: lexical, query: x, relevant: []}",
                "empty exactly when",
            ),
            (
                "{query_id: q, kind: offtopic, query: x, relevant: [a]}",
                "empty exactly when",
            ),
            (
                "{query_id: q, kind: followup, query: x, relevant: [a]}",
                "history is set",
            ),
            (
                "{query_id: q, kind: lexical, query: x, relevant: [a], history: [{user: u, assistant: a}]}",
                "history is set",
            ),
            ("{query_id: q, kind: weird, query: x, relevant: [a]}", "needs a kind"),
        ],
    )
    def test_a_query_that_contradicts_itself(
        self, tmp_path: Path, entry: str, message: str
    ) -> None:
        directory = self._dir(tmp_path, queries=f"- {entry}\n")

        with pytest.raises(support.RetrievalEvalError, match=message):
            support.load_queries(directory, {"a"})

    def test_a_floors_file_without_settings(self, tmp_path: Path) -> None:
        directory = self._dir(tmp_path, floors="floors: {}\n")

        with pytest.raises(support.RetrievalEvalError, match="malformed"):
            support.load_floors(directory)

    def test_a_file_that_is_not_the_expected_shape(self, tmp_path: Path) -> None:
        directory = self._dir(tmp_path, corpus="a: 1\n")

        with pytest.raises(support.RetrievalEvalError, match="expected a list"):
            support.load_corpus(directory)


class TestHistoryFormat:
    async def test_matches_what_the_chat_service_puts_in_the_prompt(
        self, queries: list[dict[str, Any]]
    ) -> None:
        class Cache:
            def __init__(self) -> None:
                self.data: dict[str, object] = {}

            async def get(self, key: str) -> object:
                return self.data.get(key)

            async def set(self, key: str, value: object) -> None:
                self.data[key] = value

        for q in (q for q in queries if q["kind"] == "followup"):
            manager = ChatHistoryManager(Cache(), max_turns=10)
            for turn in q["history"]:
                await manager.append_turn("c", [], turn["user"], turn["assistant"])
            _, expected = await manager.load("c")

            assert support.format_history(q["history"]) == expected


class TestHashingEmbedder:
    @staticmethod
    def _fitted() -> support.HashingEmbedder:
        embedder = support.HashingEmbedder()
        embedder.fit(
            ["refund policy for orders", "shipping and delivery", "error codes"]
        )
        return embedder

    def test_vectors_are_unit_length_and_fixed_width(self) -> None:
        vector = self._fitted().embed_query("refund an order")

        assert len(vector) == support.EMBED_DIM
        assert math.isclose(sum(x * x for x in vector), 1.0)

    def test_the_same_text_gives_the_same_vector(self) -> None:
        assert self._fitted().embed_query("refund") == self._fitted().embed_query(
            "refund"
        )

    def test_word_stems_are_close_and_unrelated_words_are_not(self) -> None:
        embedder = self._fitted()

        def cosine(a: str, b: str) -> float:
            return sum(
                x * y
                for x, y in zip(
                    embedder.embed_query(a), embedder.embed_query(b), strict=True
                )
            )

        assert cosine("refunded", "refunds") > 0.15
        assert cosine("refunded", "shipping") < 0.05

    def test_an_empty_text_is_the_zero_vector_not_an_error(self) -> None:
        assert not any(self._fitted().embed_query(""))


class TestModelEmbedderAdapter:
    class _Model:
        """Async embedder in the shape ``CachedEmbedder`` has: unnormalised rows."""

        def __init__(self) -> None:
            self.calls: list[object] = []

        async def encode(self, texts: object) -> list[list[float]]:
            self.calls.append(texts)
            rows = texts if isinstance(texts, list) else [texts]
            return [[3.0, 4.0] for _ in rows]

    def test_documents_and_queries_come_back_as_unit_vectors(self) -> None:
        model = self._Model()

        with support.ModelEmbedder(model) as embedder:
            documents = embedder.embed_documents(["a", "b"])
            query = embedder.embed_query("q")

        assert documents == [[0.6, 0.8], [0.6, 0.8]]
        assert query == [0.6, 0.8]
        assert model.calls == [["a", "b"], ["q"]]

    def test_the_real_mode_reports_and_never_gates(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(
            gate, "_real_embedder", lambda: support.ModelEmbedder(self._Model())
        )

        # A model that scores every text identically fails every floor; the
        # real mode must still exit 0 and say that no floor was applied.
        assert gate.main(["--embedder", "real", "--sweep", "0.1,0.5"]) == 0

        out = capsys.readouterr().out
        assert "report only" in out
        assert "floor" in out and "0.50" in out
