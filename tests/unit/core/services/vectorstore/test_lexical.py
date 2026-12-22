"""The keyword encoding of a text (stored, so its output may not drift)."""

from __future__ import annotations

import time

import pytest

from baselith.core.services.vectorstore.lexical import (
    DIMENSIONS,
    MAX_DOCUMENT_TERMS,
    MAX_QUERY_CHARS,
    MAX_QUERY_TERMS,
    encode_document,
    encode_query,
    lexical_text,
    tokenize,
)

pytestmark = [pytest.mark.unit]


def test_an_identifier_is_itself_and_its_parts() -> None:
    assert tokenize("Error ERR-4417: set max_idle") == [
        "error",
        "err",
        "4417",
        "set",
        "max",
        "idle",
        "err-4417",
        "max_idle",
    ]


def test_case_and_accents_do_not_matter() -> None:
    assert encode_query("Perché CAFFÈ") == encode_query("perche caffe")


def test_text_without_spaces_is_split_in_pairs() -> None:
    assert tokenize("東京都") == ["東京", "京都"]


def test_the_stored_encoding_is_frozen() -> None:
    # What is in every collection. A change here needs a new LEXICAL_VECTOR name.
    encoded = encode_document("alpha beta alpha")
    assert encoded.indices == sorted(encoded.indices)
    assert dict(zip(*encoded, strict=True)) == {
        encode_query("alpha")[0]: 1.8957,
        encode_query("beta")[0]: 1.6653,
    }
    assert encode_query("alpha beta") == [828047003, 839725743]


def test_indices_fit_the_dimensions_and_repeat_only_once() -> None:
    indices = encode_document(" ".join(f"w{i}" for i in range(500))).indices
    assert len(set(indices)) == len(indices) == 500
    assert 1 <= min(indices) and max(indices) <= DIMENSIONS


def test_a_longer_text_weighs_each_word_less() -> None:
    word = encode_query("needle")[0]
    short = encode_document("needle here")
    long = encode_document("needle " + "straw " * 400)
    weight = [dict(zip(*e, strict=True))[word] for e in (short, long)]
    assert weight[0] > weight[1] > 0


def test_sizes_are_bounded() -> None:
    words = [f"w{i}" for i in range(MAX_DOCUMENT_TERMS + 50)]
    assert len(encode_document(" ".join(words)).indices) <= MAX_DOCUMENT_TERMS
    assert encode_query(" ".join(words)) == encode_query(
        " ".join(words[:MAX_QUERY_TERMS])
    )


def test_one_endless_word_costs_no_more_than_a_text() -> None:
    # Restarting the identifier pattern inside a word made this quadratic: seconds.
    word = "a" * 20_000
    started = time.perf_counter()
    assert encode_document(word).indices == encode_document(word.upper()).indices
    assert time.perf_counter() - started < 1


def test_a_question_is_read_up_to_a_length() -> None:
    padding = "word " * (MAX_QUERY_CHARS // 5)
    assert encode_query(padding + "ERR-4417") == encode_query("word")
    assert set(encode_query("ERR-4417")) < set(encode_query("ERR-4417 " + padding))


def test_nothing_to_encode() -> None:
    assert encode_document("?! --") == ([], [])
    assert encode_query("") == []


def test_a_chunk_is_searched_by_its_names_and_text() -> None:
    payload = {"title": "Manual", "filename": "a.pdf", "text": "body", "tenant_id": "t"}
    assert lexical_text(payload) == "Manual\na.pdf\nbody"
    assert lexical_text({"title": 3, "text": None}) == ""
