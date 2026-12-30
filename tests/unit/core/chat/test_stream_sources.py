"""The opt-in ``event: sources`` frame of ``POST /chat/stream``."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.chat.stream_sources import (
    SOURCES_EVENT,
    STREAM_EVENTS_HEADER,
    accepts_sources_event,
    sources_event,
    sources_reader,
)

pytestmark = pytest.mark.unit

_SOURCES = [
    {"source": "manual.pdf", "document_id": "d1", "score": 0.91, "page": 3},
    {"source": "faq.md", "document_id": "d2", "score": None},
]


class TestOptIn:
    def test_the_header_names_the_event(self) -> None:
        assert accepts_sources_event({STREAM_EVENTS_HEADER: "sources"})

    def test_a_list_and_odd_spacing_and_case_are_accepted(self) -> None:
        assert accepts_sources_event({STREAM_EVENTS_HEADER: "reset, Sources ,x"})

    @pytest.mark.parametrize("value", ["", "source", "all", "*", "sources-v2"])
    def test_anything_else_is_not_an_opt_in(self, value: str) -> None:
        assert not accepts_sources_event({STREAM_EVENTS_HEADER: value})

    def test_no_header_is_not_an_opt_in(self) -> None:
        assert not accepts_sources_event({})


class TestFrame:
    def test_the_frame_is_one_event_with_one_json_data_line(self) -> None:
        frame = sources_event(_SOURCES, 7)

        assert frame.startswith("id: 7\nevent: sources\ndata: ")
        assert frame.endswith("\n\n") and not frame.endswith("\n\n\n")
        lines = frame.rstrip("\n").split("\n")
        assert len(lines) == 3
        assert json.loads(lines[2].removeprefix("data: ")) == {"sources": _SOURCES}

    def test_a_newline_inside_a_source_stays_inside_the_json_line(self) -> None:
        frame = sources_event([{"source": "a\nb\r\nc", "title": "x\ny"}], 1)

        assert len(frame.rstrip("\n").split("\n")) == 3
        payload = frame.split("data: ", 1)[1]
        assert json.loads(payload)["sources"][0]["source"] == "a\nb\r\nc"

    def test_no_event_id_leaves_the_id_line_out(self) -> None:
        assert sources_event(_SOURCES).startswith(f"event: {SOURCES_EVENT}\n")


class TestReader:
    def test_without_the_opt_in_there_is_no_reader(self) -> None:
        stream = SimpleNamespace(sources=_SOURCES)

        assert sources_reader({}, stream) is None

    def test_an_opted_in_stream_renders_what_it_cited(self) -> None:
        stream = SimpleNamespace(sources=_SOURCES)
        reader = sources_reader({STREAM_EVENTS_HEADER: "sources"}, stream)

        assert reader is not None
        assert reader(4) == sources_event(_SOURCES, 4)

    @pytest.mark.parametrize("cited", [None, [], ()])
    def test_a_stream_that_cited_nothing_renders_nothing(self, cited: Any) -> None:
        reader = sources_reader(
            {STREAM_EVENTS_HEADER: "sources"}, SimpleNamespace(sources=cited)
        )

        assert reader is not None and reader(1) is None

    def test_a_stream_without_the_attribute_cites_nothing(self) -> None:
        reader = sources_reader({STREAM_EVENTS_HEADER: "sources"}, object())

        assert reader is not None and reader(1) is None

    def test_citations_that_cannot_be_encoded_never_fail_the_answer(self) -> None:
        reader = sources_reader(
            {STREAM_EVENTS_HEADER: "sources"},
            SimpleNamespace(sources=[{"source": object()}]),
        )

        assert reader is not None and reader(1) is None
