"""Building blocks of the retrieval eval gate (``scripts/run_retrieval_evals.py``).

The gate grades the *logic* of retrieval over a small golden corpus, offline and
deterministically: the real chunker, the real keyword encoding and rank fusion of
hybrid search (``VECTORSTORE_HYBRID_SEARCH``), the real relevance floor, the real query condensation and the real per-document
citation collapse, with a stand-in embedder in place of a model. A green run
says that logic is intact. It says nothing about how well a real embedding
model or re-ranker retrieves; ``--embedder real`` runs the same corpus through
the configured model for a human to read, and never gates.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import math
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol

import yaml

from baselith.core.evaluation.retrieval_metrics import (
    mean,
    ndcg_at_k,
    recall_at_k,
    reciprocal_rank,
)
from baselith.core.orchestration.handlers.rag_prompt import build_rag_sources
from baselith.core.orchestration.handlers.retrieval_policy import (
    apply_relevance_floor,
    condense_query,
)
from baselith.core.services.vectorstore._hybrid import LEG_DEPTH, fuse
from baselith.core.services.vectorstore.chunking import chunk_text
from baselith.core.services.vectorstore.lexical import (
    WEAK_MATCH,
    encode_document,
    encode_query,
)
from baselith.core.utils.text_canon import canonicalize

#: Chunks the prompt would carry (``CHAT_FINAL_TOP_K``) and the metric cut-off.
TOP_K = 5
#: Width of the stand-in embedding.
EMBED_DIM = 512
KINDS = ("lexical", "semantic", "followup", "offtopic")
#: Tolerance when comparing a measured value with its floor (float noise only).
EPSILON = 1e-9

_TOKEN = re.compile(r"\w+")
#: Words shorter than this contribute their exact form only, no trigrams.
_MIN_TRIGRAM_TOKEN = 5


class RetrievalEvalError(ValueError):
    """The corpus, the queries or the floors file is malformed."""


class Embedder(Protocol):
    """What the pipeline needs from an embedder, stand-in or real."""

    def fit(self, documents: Sequence[str]) -> None:
        """Learn whatever corpus statistics the embedder uses (may do nothing)."""

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """Unit vectors for the indexed side."""

    def embed_query(self, text: str) -> list[float]:
        """The unit vector for the search side."""


def _unit(vector: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    return [x / norm for x in vector] if norm else [0.0] * len(vector)


def _feature_hash(feature: str) -> int:
    return int.from_bytes(hashlib.blake2b(feature.encode(), digest_size=8).digest())


def _features(text: str) -> dict[str, float]:
    """Canonical word and character-trigram features of ``text`` with their weights."""
    weights: dict[str, float] = {}
    for token in _TOKEN.findall(canonicalize(text)):
        weights[f"w:{token}"] = weights.get(f"w:{token}", 0.0) + 1.0
        if len(token) < _MIN_TRIGRAM_TOKEN:
            continue  # short words are mostly function words: exact match only
        padded = f"#{token}#"
        for i in range(len(padded) - 2):
            key = f"t:{padded[i : i + 3]}"
            weights[key] = weights.get(key, 0.0) + 0.35
    return weights


class HashingEmbedder:
    """Deterministic stand-in for an embedding model, with no model in it.

    TF-IDF over canonical words and character trigrams, feature-hashed to
    :data:`EMBED_DIM` signed buckets and L2-normalised. Words give it exact
    matching; trigrams give it the fuzziness that lets "refunds" find
    "refunded". It cannot relate two words that share no letters, which is
    the line between what this gate pins and what a real model adds.
    """

    def __init__(self, dim: int = EMBED_DIM) -> None:
        self._dim = dim
        self._idf: dict[str, float] = {}
        self._unseen = 1.0

    def fit(self, documents: Sequence[str]) -> None:
        df: Counter[str] = Counter()
        for document in documents:
            df.update(_features(document).keys())
        n = len(documents)
        self._idf = {f: math.log((n + 1) / (c + 1)) + 1.0 for f, c in df.items()}
        self._unseen = math.log(n + 1) + 1.0

    def _embed(self, text: str) -> list[float]:
        vector = [0.0] * self._dim
        for feature, weight in _features(text).items():
            h = _feature_hash(feature)
            sign = 1.0 if (h >> 63) & 1 else -1.0
            vector[h % self._dim] += (
                sign * weight * self._idf.get(feature, self._unseen)
            )
        return _unit(vector)

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._embed(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed(text)


class ModelEmbedder:
    """Adapter over the configured embedding model (``--embedder real``).

    Holds one event loop for its lifetime: the model's remote client and cache
    are bound to the loop they were first used on.
    """

    def __init__(self, model: Any) -> None:
        self._model = model
        self._runner = asyncio.Runner()

    def __enter__(self) -> ModelEmbedder:
        return self

    def __exit__(self, *exc: object) -> None:
        self._runner.close()

    def fit(self, documents: Sequence[str]) -> None:
        return None

    def _run(self, call: Callable[..., Any], *args: Any) -> list[list[float]]:
        async def go() -> Any:
            result = call(*args)
            return await result if inspect.isawaitable(result) else result

        return [_unit([float(x) for x in row]) for row in self._runner.run(go())]

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return self._run(self._model.encode, list(texts))

    def embed_query(self, text: str) -> list[float]:
        from baselith.core.nlp.roles import aencode_query

        return self._run(lambda t: aencode_query(self._model, [t]), text)[0]


@dataclass(frozen=True)
class Chunk:
    """One indexed chunk and the document it came from."""

    chunk_id: str
    doc_id: str
    text: str


@dataclass(frozen=True)
class Settings:
    """Fixed parameters of a run; they live in ``floors.yaml``, so editing one is a dataset change."""

    chunk_size: int
    chunk_overlap: int
    relevance_floor: float
    condensation_max_words: int


#: pipeline name -> (hybrid fusion, query condensation, relevance floor)
PIPELINES: dict[str, tuple[bool, bool, bool]] = {
    "dense": (False, False, False),
    "hybrid": (True, False, False),
    "hybrid_concat": (True, True, False),
    "recommended": (True, True, True),
}


def _load_yaml(path: Path, kind: type) -> Any:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise RetrievalEvalError(f"{path.name}: cannot read: {exc}") from exc
    if not isinstance(data, kind):
        raise RetrievalEvalError(f"{path.name}: expected a {kind.__name__}")
    return data


def load_corpus(directory: Path) -> list[dict[str, str]]:
    """``corpus.yaml``: a list of ``{doc_id, text}`` with unique ids."""
    docs = _load_yaml(directory / "corpus.yaml", list)
    ids = [d.get("doc_id") if isinstance(d, dict) else None for d in docs]
    if not all(isinstance(i, str) and i for i in ids) or len(set(ids)) != len(ids):
        raise RetrievalEvalError("corpus.yaml: every entry needs a unique doc_id")
    if not all(isinstance(d.get("text"), str) and d["text"].strip() for d in docs):
        raise RetrievalEvalError("corpus.yaml: every entry needs non-empty text")
    return [{"doc_id": d["doc_id"], "text": d["text"]} for d in docs]


def load_queries(directory: Path, doc_ids: set[str]) -> list[dict[str, Any]]:
    """``queries.yaml``: validated against the corpus."""
    queries = _load_yaml(directory / "queries.yaml", list)
    seen: set[str] = set()
    for q in queries:
        qid = q.get("query_id") if isinstance(q, dict) else None
        where = f"queries.yaml[{qid}]"
        if not isinstance(qid, str) or not qid or qid in seen:
            raise RetrievalEvalError(
                "queries.yaml: every entry needs a unique query_id"
            )
        seen.add(qid)
        if q.get("kind") not in KINDS or not str(q.get("query") or "").strip():
            raise RetrievalEvalError(f"{where}: needs a kind from {KINDS} and a query")
        relevant = q.get("relevant") or []
        if (q["kind"] == "offtopic") != (not relevant):
            raise RetrievalEvalError(
                f"{where}: relevant is empty exactly when offtopic"
            )
        if not set(relevant) <= doc_ids:
            raise RetrievalEvalError(
                f"{where}: relevant names a document not in the corpus"
            )
        history = q.get("history") or []
        if (q["kind"] == "followup") != bool(history):
            raise RetrievalEvalError(f"{where}: history is set exactly when followup")
        if not all(
            isinstance(t, dict) and {"user", "assistant"} <= set(t) for t in history
        ):
            raise RetrievalEvalError(f"{where}: history turns need user and assistant")
    return queries


def load_floors(directory: Path) -> tuple[Settings, dict[str, dict[str, float]]]:
    """``floors.yaml``: the run settings and the per-pipeline metric floors."""
    data = _load_yaml(directory / "floors.yaml", dict)
    try:
        settings = Settings(**data["settings"])
        floors = {
            p: {str(m): float(v) for m, v in ms.items()}
            for p, ms in data["floors"].items()
        }
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise RetrievalEvalError(
            f"floors.yaml: malformed settings or floors: {exc}"
        ) from exc
    return settings, floors


def format_history(turns: Sequence[Mapping[str, str]]) -> str:
    """Turns as ``ChatHistoryManager.load`` formats them for the prompt."""
    return "\n\n".join(
        f"User: {t['user'].strip()}\nAssistant: {t['assistant'].strip()}" for t in turns
    )


def build_chunks(
    corpus: Sequence[Mapping[str, str]], settings: Settings
) -> list[Chunk]:
    """Split every document with the real chunker."""
    return [
        Chunk(f"{doc['doc_id']}#{i}", doc["doc_id"], piece)
        for doc in corpus
        for i, piece in enumerate(
            chunk_text(doc["text"], settings.chunk_size, settings.chunk_overlap)
        )
    ]


@dataclass(frozen=True)
class Hit:
    """One ranked chunk: ``id`` is the chunk's, as the fusion expects."""

    id: str
    score: float


class KeywordIndex:
    """The stored keyword encoding, searched the way the vector stores do.

    The encoding is the product's; the sum over the question's words, each
    weighed by how rare it is, is what Qdrant and Postgres compute from it.
    """

    def __init__(self, chunks: Sequence[Chunk]) -> None:
        self._documents = {
            c.chunk_id: dict(zip(*encode_document(c.text), strict=True)) for c in chunks
        }
        self._holding = Counter(w for doc in self._documents.values() for w in doc)

    def search(self, text: str) -> list[Hit]:
        total = len(self._documents)
        rarity = {
            word: math.log(1 + (total - n + 0.5) / (n + 0.5))
            for word in encode_query(text)
            if (n := self._holding[word])
        }
        hits = [
            Hit(chunk_id, sum(rarity[w] * doc[w] for w in rarity.keys() & doc.keys()))
            for chunk_id, doc in self._documents.items()
        ]
        hits.sort(key=lambda h: -h.score)
        best = hits[0].score if hits else 0.0
        return [h for h in hits[:LEG_DEPTH] if h.score and h.score >= best * WEAK_MATCH]


class Retriever:
    """The indexed corpus and the two ways to search it."""

    def __init__(self, chunks: Sequence[Chunk], embedder: Embedder) -> None:
        self._chunks = list(chunks)
        self._embedder = embedder
        embedder.fit([c.text for c in self._chunks])
        self._vectors = embedder.embed_documents([c.text for c in self._chunks])
        self._keywords = KeywordIndex(self._chunks)

    def _dense(self, search_text: str) -> list[Hit]:
        query = self._embedder.embed_query(search_text)
        scored = [
            Hit(c.chunk_id, sum(a * b for a, b in zip(query, v, strict=True)))
            for c, v in zip(self._chunks, self._vectors, strict=True)
        ]
        scored.sort(key=lambda h: -h.score)  # stable: ties keep corpus order
        return scored

    def search(self, search_text: str, *, hybrid: bool) -> list[Any]:
        """The top :data:`TOP_K` chunks, shaped like vector-store hits.

        ``score`` is the dense cosine of the chunk to the query in both
        modes, which is what a store hands the relevance floor.
        """
        dense = self._dense(search_text)
        cosine = {h.id: h.score for h in dense}
        ranked = dense[:TOP_K]
        if hybrid:
            keywords = self._keywords.search(search_text)
            ranked = fuse(dense[:LEG_DEPTH], keywords)[:TOP_K]
        by_id = {c.chunk_id: c for c in self._chunks}
        return [
            SimpleNamespace(
                document=SimpleNamespace(
                    id=h.id,
                    content=by_id[h.id].text,
                    metadata={"document_id": by_id[h.id].doc_id},
                ),
                score=cosine[h.id],
            )
            for h in ranked
        ]


def _group_metrics(rows: Sequence[tuple[list[str], list[str]]]) -> dict[str, float]:
    return {
        f"recall_at_{TOP_K}": mean(recall_at_k(r, rel, TOP_K) for r, rel in rows),
        "mrr": mean(reciprocal_rank(r, rel) for r, rel in rows),
        f"ndcg_at_{TOP_K}": mean(ndcg_at_k(r, rel, TOP_K) for r, rel in rows),
    }


def run_pipeline(
    retriever: Retriever,
    queries: Sequence[Mapping[str, Any]],
    settings: Settings,
    *,
    hybrid: bool,
    condense: bool,
    floor: bool,
) -> dict[str, float]:
    """Metrics of one pipeline over every query, overall and per kind."""
    rows: dict[str, list[tuple[list[str], list[str]]]] = {k: [] for k in KINDS}
    abstained: list[float] = []
    for q in queries:
        text = condense_query(
            q["query"],
            format_history(q.get("history") or []),
            mode="concat" if condense else "off",
            max_words=settings.condensation_max_words,
        )
        hits = retriever.search(text, hybrid=hybrid)
        if floor:
            hits = apply_relevance_floor(hits, settings.relevance_floor).kept
        if q["kind"] == "offtopic":
            abstained.append(0.0 if hits else 1.0)
            continue
        ranked = [s["document_id"] for s in build_rag_sources(hits)]
        rows[q["kind"]].append((ranked, list(q["relevant"])))
    metrics: dict[str, float] = {}
    answerable = [row for kind in KINDS for row in rows[kind]]
    for group, group_rows in (("all", answerable), *((k, rows[k]) for k in KINDS[:3])):
        if group_rows:
            metrics.update(
                {f"{group}.{m}": v for m, v in _group_metrics(group_rows).items()}
            )
    if abstained:
        metrics["offtopic.abstain_rate"] = mean(abstained)
    return metrics


def evaluate(
    corpus: Sequence[Mapping[str, str]],
    queries: Sequence[Mapping[str, Any]],
    settings: Settings,
    embedder: Embedder,
) -> dict[str, dict[str, float]]:
    """Every pipeline's metrics, plus what condensation adds to follow-ups."""
    retriever = Retriever(build_chunks(corpus, settings), embedder)
    report = {
        name: run_pipeline(retriever, queries, settings, hybrid=h, condense=c, floor=f)
        for name, (h, c, f) in PIPELINES.items()
    }
    plain, condensed = report["hybrid"], report["hybrid_concat"]
    report["condensation_gain"] = {
        key: condensed[key] - plain[key]
        for key in (f"followup.recall_at_{TOP_K}", "followup.mrr")
        if key in plain and key in condensed
    }
    return report


def check_floors(
    report: Mapping[str, Mapping[str, float]],
    floors: Mapping[str, Mapping[str, float]],
) -> list[str]:
    """Violations: a metric below its floor, or one the report does not carry."""
    problems: list[str] = []
    for pipeline, metrics in floors.items():
        for metric, floor in metrics.items():
            measured = report.get(pipeline, {}).get(metric)
            if measured is None:
                problems.append(f"{pipeline}.{metric}: not measured")
            elif measured < floor - EPSILON:
                problems.append(
                    f"{pipeline}.{metric}: {measured:.4f} is below floor {floor:.4f}"
                )
    return problems
