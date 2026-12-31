"""Question/answer chunking."""

import time

import pytest

from baselith.core.services.vectorstore import qa_splitter
from baselith.core.services.vectorstore.qa_splitter import (
    MAX_ANSWER_CHARS,
    MAX_QUESTION_CHARS,
    QAPair,
    QASplitter,
    parse_qa_pairs,
    qa_ingestion_chunks,
)

pytestmark = [pytest.mark.unit]


class TestLabelled:
    def test_q_and_a_lines_with_multiline_answers(self):
        text = "Q: How do I reset?\nA: Open Settings.\nThen Security.\n\nQ: Price?\nA: 10 EUR\n"
        assert parse_qa_pairs(text) == [
            QAPair("How do I reset?", "Open Settings.\nThen Security."),
            QAPair("Price?", "10 EUR"),
        ]

    @pytest.mark.parametrize(
        "text",
        [
            "Question: Why?\nAnswer: Because.",
            "1. Q: Why?\n   A: Because.",
            "- Q1. Why?\n- A1. Because.",
            "**Q:** Why?\n**A:** Because.",
            "q: Why?\na: Because.",
        ],
    )
    def test_label_variants(self, text):
        assert parse_qa_pairs(text) == [QAPair("Why?", "Because.")]

    def test_multiline_question(self):
        text = "Q: First line\nsecond line?\nA: yes"
        assert parse_qa_pairs(text) == [QAPair("First line\nsecond line?", "yes")]

    def test_question_without_answer_is_dropped(self):
        assert parse_qa_pairs("Q: lonely?\n\nQ: Why?\nA: Because.") == [
            QAPair("Why?", "Because.")
        ]

    def test_labels_inside_a_code_fence_are_content(self):
        text = "Q: Show a sample?\nA: Here:\n```\nQ: not a question\nA: not an answer\n```\nDone."
        (pair,) = parse_qa_pairs(text)
        assert pair.question == "Show a sample?"
        assert "Q: not a question" in pair.answer and pair.answer.endswith("Done.")


class TestTable:
    def test_csv_with_quoted_commas(self):
        text = 'question,answer\nWhat is X?,"A thing, really"\nWho?,Me\n'
        assert parse_qa_pairs(text) == [
            QAPair("What is X?", "A thing, really"),
            QAPair("Who?", "Me"),
        ]

    def test_tsv_and_semicolons_and_extra_columns(self):
        tsv = "id\tQuestion\tAnswer\n1\tWhy?\tBecause\n"
        assert parse_qa_pairs(tsv) == [QAPair("Why?", "Because")]
        semi = "Question;Answer\nWhy?;Because\n"
        assert parse_qa_pairs(semi) == [QAPair("Why?", "Because")]

    def test_rows_with_a_blank_side_are_skipped(self):
        assert parse_qa_pairs("question,answer\nWhy?,\n,Because\nOk?,Yes\n") == [
            QAPair("Ok?", "Yes")
        ]

    def test_a_header_without_both_columns_is_not_a_table(self):
        assert parse_qa_pairs("question,reply\nWhy?,Because\n") == []


class TestMarkdownFaq:
    def test_headings_ending_in_a_question_mark(self):
        text = "# FAQ\n\n## How to pay?\nUse a card.\n\n## Not a question\nignored\n\n### Refunds?\nWithin 14 days.\n"
        assert parse_qa_pairs(text) == [
            QAPair("How to pay?", "Use a card."),
            QAPair("Refunds?", "Within 14 days."),
        ]

    def test_hash_lines_inside_a_fence_are_not_headings(self):
        text = "## Install?\n```\n# comment?\nrun it\n```\nthen go\n"
        (pair,) = parse_qa_pairs(text)
        assert "# comment?" in pair.answer and pair.answer.endswith("then go")


class TestBounds:
    def test_prose_yields_nothing(self):
        assert parse_qa_pairs("Just some prose. Nothing to see?") == []
        assert parse_qa_pairs("") == []

    def test_oversized_question_is_dropped_and_answer_is_cut(self):
        long_q = (
            "Q: "
            + "x" * (MAX_QUESTION_CHARS + 1)
            + "\nA: a\nQ: ok?\nA: "
            + "y" * (MAX_ANSWER_CHARS + 50)
        )
        (pair,) = parse_qa_pairs(long_q)
        assert pair.question == "ok?" and len(pair.answer) == MAX_ANSWER_CHARS

    def test_pair_count_is_capped(self, monkeypatch):
        monkeypatch.setattr(qa_splitter, "MAX_PAIRS", 3)
        text = "".join(f"Q: q{i}?\nA: a{i}\n" for i in range(10))
        assert len(parse_qa_pairs(text)) == 3
        csv_text = "question,answer\n" + "".join(f"q{i}?,a{i}\n" for i in range(10))
        assert len(parse_qa_pairs(csv_text)) == 3
        faq = "".join(f"## q{i}?\na{i}\n" for i in range(10))
        assert len(parse_qa_pairs(faq)) == 3


def test_splitter_interface():
    text = "Q: Why?\nA: Because."
    splitter = QASplitter()
    assert splitter.split_text(text) == ["Q: Why?\nA: Because."]
    (chunk,) = splitter.split(text)
    assert chunk.text == "Q: Why?\nA: Because." and chunk.metadata == {
        "question": "Why?"
    }


def test_ingestion_chunks_embed_the_question_and_store_the_pair():
    (chunk,) = qa_ingestion_chunks("Q: Why?\nA: Because.")
    assert chunk["embedding_text"] == "Why?"
    assert chunk["text"] == chunk["chunk_body"] == "Q: Why?\nA: Because."
    assert chunk["question"] == "Why?"


@pytest.mark.parametrize(
    "line",
    [
        "question" + " " * 32_000 + "!",
        "Q: a\nanswer" + " " * 32_000 + "!",
        "# a" + " " * 32_000 + "x",
        "# a" + "#" * 32_000 + "x",
        "question,answer" + ',"' * 16_000,
        "question,answer" + ",'a " * 8_000,
        'question,answer,"a",' + '"' * 32_000 + "x",
        "question,answer,'a'," + "'" * 32_000 + "x",
    ],
    ids=[
        "question",
        "answer",
        "heading",
        "closing",
        "quotes",
        "single-quotes",
        "quote-run",
        "single-quote-run",
    ],
)
def test_a_hostile_line_is_parsed_in_linear_time(line: str) -> None:
    started = time.perf_counter()
    parse_qa_pairs(line)
    assert time.perf_counter() - started < 0.25


@pytest.mark.parametrize(
    "heading",
    ["# Why?", "## Why? ##", "# Why?###", "#   Why?   #  ", "###### Why?"],
)
def test_a_heading_is_read_with_or_without_closing_marks(heading: str) -> None:
    (pair,) = parse_qa_pairs(f"{heading}\nBecause.")
    assert (pair.question, pair.answer) == ("Why?", "Because.")


@pytest.mark.parametrize("label", ["Q1:", "Q 1 :", "question 12)", "Question  :"])
def test_a_label_may_carry_a_number(label: str) -> None:
    (pair,) = parse_qa_pairs(f"{label} Why?\nA: Because.")
    assert pair.question == "Why?"


@pytest.mark.parametrize(
    ("header", "row"),
    [
        ('"Question, in full";Answer', "Why?;Because."),
        ("question, answer", '"Why?", "Because."'),
        ("'question','answer'", "'Why?','Because.'"),
        ("question\tanswer", "Why?\tBecause."),
        ('"question","answer"', '"Why?","Because."'),
    ],
)
def test_the_way_a_table_is_written_is_read_from_its_header(
    header: str, row: str
) -> None:
    (pair,) = parse_qa_pairs(f"{header}\n{row}")
    assert (pair.question, pair.answer) == ("Why?", "Because.")


def test_a_doubled_quote_in_a_table_is_one_quote() -> None:
    (pair,) = parse_qa_pairs('question,answer\n"What is ""x""?",A letter.')
    assert pair.question == 'What is "x"?'


@pytest.mark.parametrize(
    "rows",
    ["Why?," + "x" * 200_000, 'Why?,"' + "a line\n" * 30_000],
    ids=["long-cell", "unclosed-quote"],
)
def test_a_table_with_an_unreadable_row_says_which_one(rows: str) -> None:
    with pytest.raises(qa_splitter.UnreadableTableError, match="starts at line 5"):
        parse_qa_pairs(f"\n\nquestion,answer\nHow?,So.\n{rows}")


def test_labelled_lines_are_read_when_the_first_line_only_looks_like_a_table() -> None:
    text = 'Question, answer\nQ: Why?\nA: Because.\n"' + "a line\n" * 30_000
    (pair,) = parse_qa_pairs(text)
    assert pair.question == "Why?"


def test_a_table_with_old_mac_line_ends_is_read() -> None:
    pairs = parse_qa_pairs("question,answer\rWhy?,Because.\rHow?,So.")
    assert [(p.question, p.answer) for p in pairs] == [
        ("Why?", "Because."),
        ("How?", "So."),
    ]


@pytest.mark.parametrize(
    "text",
    [
        "# Questions and answers\n\n## Why?\nBecause.",
        "Questions and answers\n\nQ: Why?\nA: Because.",
        "Question & answer, 2026\nQ: Why?\nA: Because.",
    ],
    ids=["markdown", "labelled", "with-a-comma"],
)
def test_a_title_naming_both_is_not_a_table(text: str) -> None:
    (pair,) = parse_qa_pairs(text)
    assert (pair.question, pair.answer) == ("Why?", "Because.")


def test_an_answer_column_may_mention_the_question() -> None:
    (pair,) = parse_qa_pairs("Question,Answer to the question\nWhy?,Because.")
    assert (pair.question, pair.answer) == ("Why?", "Because.")
