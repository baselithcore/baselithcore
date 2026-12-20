#!/usr/bin/env python3
"""Deterministic retrieval eval gate.

Runs the golden corpus in ``evals/retrieval/`` through the retrieval logic
(chunker, BM25, rank fusion, relevance floor, query condensation) and exits 1
when a metric falls below its floor in ``evals/retrieval/floors.yaml``. No
model, no API key, no network.

What a green run means, and what it does not: the dense leg is a stand-in
embedder (hashed TF-IDF over words and character trigrams), so the gate pins
that the *logic* is intact: a changed tokenizer, BM25 parameter, fusion weight,
floor comparison or condensation rule moves a metric. It cannot see an
embedding-model or re-ranker regression, because no model runs. For that,
``--embedder real`` runs the same corpus through the configured model and
prints the numbers for a human; it never fails the build and its numbers are
not comparable with the floors.

Usage:
    python scripts/run_retrieval_evals.py [--dir evals/retrieval] [--report out.json]
    python scripts/run_retrieval_evals.py --embedder real --sweep 0.2,0.3,0.4

``--sweep`` prints, for each candidate ``CHAT_MIN_RELEVANCE_SCORE``, the recall
of answerable queries and how many unanswerable ones come back empty: the
numbers to calibrate the floor for your own re-ranker. Needs the ``rag`` extra.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from scripts.retrieval_eval_support import (  # noqa: E402
    PIPELINES,
    TOP_K,
    Embedder,
    HashingEmbedder,
    ModelEmbedder,
    RetrievalEvalError,
    Retriever,
    build_chunks,
    check_floors,
    evaluate,
    load_corpus,
    load_floors,
    load_queries,
    run_pipeline,
)


def _print_report(report: dict[str, dict[str, float]]) -> None:
    for pipeline, metrics in report.items():
        print(f"{pipeline}")
        for metric, value in sorted(metrics.items()):
            print(f"  {metric:<24} {value:.4f}")


def _real_embedder() -> ModelEmbedder:
    from baselith.core.config import get_vectorstore_config
    from baselith.core.nlp import get_embedder

    return ModelEmbedder(get_embedder(get_vectorstore_config().embedding_model))


def _print_sweep(
    floors: list[float], corpus: list, queries: list, settings, embedder: Embedder
) -> None:
    retriever = Retriever(build_chunks(corpus, settings), embedder)
    recall, abstain = f"all.recall_at_{TOP_K}", "offtopic.abstain_rate"
    print(f"{'floor':>6}  {recall:>16}  {abstain:>22}")
    for floor in floors:
        metrics = run_pipeline(
            retriever,
            queries,
            dataclasses.replace(settings, relevance_floor=floor),
            hybrid=False,
            condense=True,
            floor=True,
        )
        print(
            f"{floor:>6.2f}  {metrics.get(recall, 0.0):>16.4f}  {metrics.get(abstain, 0.0):>22.4f}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", default=str(REPO_ROOT / "evals" / "retrieval"))
    parser.add_argument("--embedder", choices=("standin", "real"), default="standin")
    parser.add_argument("--report", default=None, help="Write the metrics as JSON here")
    parser.add_argument(
        "--sweep", default=None, help="Comma-separated floors to compare"
    )
    args = parser.parse_args(argv)
    directory = Path(args.dir)

    try:
        corpus = load_corpus(directory)
        queries = load_queries(directory, {d["doc_id"] for d in corpus})
        settings, floors = load_floors(directory)
        for name in floors:
            if name not in PIPELINES and name != "condensation_gain":
                raise RetrievalEvalError(f"floors.yaml: unknown pipeline {name!r}")
    except RetrievalEvalError as exc:
        print(f"retrieval eval gate: {exc}", file=sys.stderr)
        return 2

    if args.embedder == "real":
        with _real_embedder() as model:
            report = evaluate(corpus, queries, settings, model)
            _print_report(report)
            if args.sweep:
                _print_sweep(
                    [float(x) for x in args.sweep.split(",")],
                    corpus,
                    queries,
                    settings,
                    model,
                )
        print(
            "\nreal embedder: report only, floors not applied. The `recommended` "
            f"pipeline above uses the stand-in's floor ({settings.relevance_floor}); "
            "pass --sweep to compare floors for this model."
        )
        return 0

    embedder = HashingEmbedder()
    report = evaluate(corpus, queries, settings, embedder)
    if args.report:
        Path(args.report).write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n"
        )
    _print_report(report)
    if args.sweep:
        _print_sweep(
            [float(x) for x in args.sweep.split(",")],
            corpus,
            queries,
            settings,
            embedder,
        )
    problems = check_floors(report, floors)
    for line in problems:
        print(f"ERROR: {line}", file=sys.stderr)
    if problems:
        print(
            f"retrieval eval gate: {len(problems)} metric(s) below floor",
            file=sys.stderr,
        )
        return 1
    print("retrieval eval gate: all floors met")
    return 0


if __name__ == "__main__":
    sys.exit(main())
