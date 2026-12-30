"""Precomputed chunks are caller input: what they may say about passages."""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.models.domain import Document
from baselith.core.services.vectorstore import _indexing
from baselith.core.services.vectorstore._indexing import (
    MAX_PARENT_ID_CHARS,
    MAX_PARENT_TEXT_CHARS,
    _normalise_precomputed_chunks,
)
from baselith.core.services.vectorstore.chunking import (
    PARENT_FIRST,
    PARENT_ID,
    PARENT_PAYLOAD_KEYS,
    PARENT_TEXT,
)
from baselith.core.services.vectorstore.parent_chunks import hierarchical_chunks

pytestmark = [pytest.mark.unit]


def _payloads(*chunks: Any) -> list[dict[str, Any]]:
    doc = Document(id="d", content="the document", metadata={})
    _, _, payloads = _normalise_precomputed_chunks(
        doc, {"ingestion_chunks": list(chunks)}
    )
    return payloads


def _chunk(**fields: Any) -> dict[str, Any]:
    return {"text": "small chunk", PARENT_ID: "p1", PARENT_FIRST: 0, **fields}


@pytest.mark.parametrize(
    "bad_id",
    [
        ["a"],
        {"a": 1},
        7,
        1.5,
        True,
        None,
        b"bytes",
        ("a",),
        "",
        "i" * (MAX_PARENT_ID_CHARS + 1),
    ],
)
def test_a_passage_id_that_is_not_short_text_makes_a_plain_chunk(bad_id: Any) -> None:
    (payload,) = _payloads(_chunk(**{PARENT_ID: bad_id, PARENT_TEXT: "the passage"}))

    assert not PARENT_PAYLOAD_KEYS.intersection(payload)
    # Stored like any chunk that never named a passage.
    assert payload["chunk_body"] == "small chunk"


def test_a_passage_id_at_the_cap_is_kept() -> None:
    longest = "i" * MAX_PARENT_ID_CHARS
    (payload,) = _payloads(_chunk(**{PARENT_ID: longest, PARENT_TEXT: "the passage"}))

    assert payload == {PARENT_ID: longest, PARENT_FIRST: 0, PARENT_TEXT: "the passage"}


@pytest.mark.parametrize(
    "bad_text",
    [
        "x" * (MAX_PARENT_TEXT_CHARS + 1),
        "x" * 10_000_000,
        ["the", "passage"],
        {"text": "the passage"},
        42,
        None,
        b"the passage",
    ],
)
def test_passage_text_that_is_not_a_bounded_string_is_left_out(bad_text: Any) -> None:
    (payload,) = _payloads(_chunk(headings=["H"], **{PARENT_TEXT: bad_text}))

    # Still a chunk of its passage; only the oversized or mistyped copy goes.
    assert payload == {PARENT_ID: "p1", PARENT_FIRST: 0, "headings": ["H"]}


def test_passage_text_at_the_cap_is_kept() -> None:
    text = "x" * MAX_PARENT_TEXT_CHARS
    (payload,) = _payloads(_chunk(**{PARENT_TEXT: text}))

    assert payload[PARENT_TEXT] == text


@pytest.mark.parametrize("bad_first", ["0", [0], 1.0, True, -1, None])
def test_a_first_chunk_index_that_is_not_a_count_is_left_out(bad_first: Any) -> None:
    (payload,) = _payloads(_chunk(**{PARENT_FIRST: bad_first}))

    assert payload == {PARENT_ID: "p1"}


def test_one_bad_chunk_does_not_cost_the_others_their_passage() -> None:
    good, bad = _payloads(
        _chunk(**{PARENT_TEXT: "the passage"}),
        _chunk(**{PARENT_ID: ["p1"], PARENT_TEXT: "x" * 10_000_000}),
    )

    assert good == {PARENT_ID: "p1", PARENT_FIRST: 0, PARENT_TEXT: "the passage"}
    assert not PARENT_PAYLOAD_KEYS.intersection(bad)


def test_what_was_left_out_is_logged_once_per_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        _indexing.logger, "warning", lambda event, **kw: calls.append((event, kw))
    )

    _payloads(*[_chunk(**{PARENT_ID: ["p"], PARENT_TEXT: 1}) for _ in range(50)])
    assert calls == [
        (
            "indexing_parent_chunk_fields_dropped",
            {"document_id": "d", "keys": sorted(PARENT_PAYLOAD_KEYS)},
        )
    ]

    calls.clear()
    _payloads(_chunk(**{PARENT_TEXT: "the passage"}), {"text": "no passage at all"})
    assert calls == []


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("plain.txt", "x" * 50_000),
        ("words.txt", "word " * 20_000),
        ("lines.txt", "\n".join(f"line {n}" for n in range(20_000))),
        ("wide.txt", "東京" * 20_000),
        ("heading.md", "# " + "H" * 5000 + "\n\n" + "body " * 3000),
        ("fence.md", "# A\n\n```\n" + "code line\n" * 2000 + "```\n"),
        (
            "sections.md",
            "".join(
                f"{'#' * (n % 6 + 1)} Title {n} {'t' * 300}\n\n" + "w " * 900 + "\n\n"
                for n in range(30)
            ),
        ),
        (
            "code.py",
            "def f():\n    x = '"
            + "y" * 9000
            + "'\n"
            + "\n".join(f"def g{n}():\n    return {n}\n" for n in range(500)),
        ),
    ],
)
def test_everything_the_chunker_makes_is_stored_as_it_is(
    name: str, content: str
) -> None:
    """The caps are the chunker's own: none of its passages may be cut off."""
    chunks = hierarchical_chunks("d", content, name)
    assert any(PARENT_TEXT in chunk for chunk in chunks)

    payloads = _payloads(*chunks)

    assert payloads == [
        {key: chunk[key] for key in ("headings", *PARENT_PAYLOAD_KEYS) if key in chunk}
        for chunk in chunks
    ]
