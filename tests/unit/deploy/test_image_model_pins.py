"""The models baked into the image are named by commit and checked by digest.

A build that reads a repository's ``main`` ships whatever was pushed there last,
and nothing else in the pipeline looks at the weights.
"""

from __future__ import annotations

import re
from pathlib import Path

DOCKERFILE = (Path(__file__).resolve().parents[3] / "Dockerfile").read_text(
    encoding="utf-8"
)


def _args() -> dict[str, str]:
    return dict(re.findall(r'^ARG (\w+)="([^"]*)"$', DOCKERFILE, flags=re.M))


def _step(marker: str) -> str:
    """The inline Python program that contains ``marker``."""
    programs = re.findall(r"<<'PY'\n(.*?)\nPY\n", DOCKERFILE, flags=re.S)
    return next(p for p in programs if marker in p)


def test_every_downloaded_model_has_a_digest() -> None:
    args = _args()
    for name in ("SPACY_MODEL_SHA256", "EMBEDDER_SHA256", "RERANKER_SHA256"):
        assert re.fullmatch(r"[0-9a-f]{64}", args[name]), name
    assert "#sha256=${SPACY_MODEL_SHA256}" in DOCKERFILE


def test_the_embedder_and_the_reranker_are_read_at_a_commit() -> None:
    args = _args()
    for name in ("EMBEDDER_REVISION", "RERANKER_REVISION"):
        assert re.fullmatch(r"[0-9a-f]{40}", args[name]), name
    step = _step("SentenceTransformer")
    compile(step, "Dockerfile", "exec")
    assert "loader(name, revision=revision)" in step
    assert "if found != expected:" in step


def test_docling_is_read_at_commits_and_every_kept_file_is_checked() -> None:
    step = _step("download_models(")
    compile(step, "Dockerfile", "exec")
    revisions = re.findall(r'"docling-project/[\w-]+": "(\w+)"', step)
    assert len(revisions) >= 4
    assert all(re.fullmatch(r"[0-9a-f]{40}", r) for r in revisions), revisions
    assert "huggingface_hub.snapshot_download = pinned_download" in step

    digests = dict(re.findall(r'"([^"]+)":\n\s+"([0-9a-f]{64})"', step))
    kept = " ".join(digests)
    for family in ("RapidOcr/", "--docling-layout-heron/", "--docling-models/"):
        assert family in kept, family
    assert "if unknown or missing:" in step
