"""The search tool over the tools an agent is not shown."""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.orchestration.tool_output import wrap_untrusted
from baselith.core.reasoning.react_types import (
    ToolDefinition,
    loaded_tools,
    suggested_tools,
)
from baselith.core.reasoning.tool_search import (
    MAX_RESULTS,
    SEARCH_TOOL_NAME,
    search_tool,
    searchable,
    with_tool_search,
)
from baselith.core.services.llm.tool_calling import ToolCall

pytestmark = pytest.mark.unit


def _tool(name: str, description: str, **parameters: str) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        fn=lambda **_: "ok",
        description=description,
        category="read_only",
        parameters={
            "type": "object",
            "properties": {p: {"type": t} for p, t in parameters.items()},
        },
    )


HIDDEN = searchable(
    [
        _tool("gmail__send_email", "Send an email message", to="string"),
        _tool("getWeatherForecast", "Forecast for a place", city="string"),
        _tool("stripe__refund", "Give money back for a charge", charge_id="string"),
        _tool("jira__log_work", "Record hours on a ticket", hours="number"),
        _tool("fs__rename_files", "Rename files on disk", path="string"),
        _tool("notion__append", "Add a paragraph to a page", page="string"),
    ]
)


def _by_name(*tools: ToolDefinition) -> dict[str, ToolDefinition]:
    return {tool.name: tool for tool in tools}


class _Embedder:
    """Knows two topics, in any language, and counts what it is asked."""

    TOPICS = (("refund", "money", "rimborsa"), ("weather", "forecast", "tempo"))

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.batches: list[int] = []

    async def encode(self, texts: list[str], **_: Any) -> list[list[float]]:
        if self.fail:
            raise RuntimeError("no model here")
        self.batches.append(len(texts))
        return [
            [float(any(w in t.lower() for w in words)) for words in self.TOPICS] + [0.1]
            for t in texts
        ]


@pytest.mark.asyncio
class TestRanking:
    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ("send an email to bob", "gmail__send_email"),
            ("weather in Oslo", "getWeatherForecast"),  # camelCase is split
            ("file", "fs__rename_files"),  # a plural is its singular
            ("charge_id", "stripe__refund"),  # an argument name
        ],
    )
    async def test_finds_a_tool_by_what_it_does(
        self, query: str, expected: str
    ) -> None:
        finder = search_tool(HIDDEN).finder
        assert finder is not None
        assert (await finder.suggest(query))[0] == expected

    async def test_a_tool_named_in_the_query_comes_first(self) -> None:
        others = searchable(_tool(f"other_{i}", "Unrelated") for i in range(9))
        tools = [*HIDDEN, *others, *searchable([_tool("ping", "Check it is alive")])]
        finder = search_tool(tools, _Embedder()).finder
        assert finder is not None
        found = await finder.suggest("refund, or ping")
        assert found[:2] == ("ping", "stripe__refund")
        assert len(found) == MAX_RESULTS

    @pytest.mark.parametrize("query", ["", "   ", "zzz qqq"])
    async def test_nothing_matches(self, query: str) -> None:
        tool = search_tool(HIDDEN)
        assert "No tool matches" in await tool.fn(query=query)
        assert tool.finder is not None
        assert await tool.finder.suggest(query) == ()

    async def test_by_meaning_finds_a_request_in_another_language(self) -> None:
        embedder = _Embedder()
        by_word = search_tool(HIDDEN).finder
        by_meaning = search_tool(HIDDEN, embedder).finder
        assert by_word is not None and by_meaning is not None
        assert await by_word.suggest("rimborsa ch_9") == ()
        assert (await by_meaning.suggest("rimborsa ch_9"))[0] == "stripe__refund"

    async def test_the_tools_are_embedded_once(self) -> None:
        embedder = _Embedder()
        finder = search_tool(HIDDEN, embedder).finder
        assert finder is not None
        await finder.suggest("refund")
        await finder.suggest("weather")
        assert embedder.batches == [len(HIDDEN), 1, 1]

    async def test_a_failing_embedder_leaves_the_keywords(self) -> None:
        embedder = _Embedder(fail=True)
        finder = search_tool(HIDDEN, embedder).finder
        assert finder is not None
        assert (await finder.suggest("send email"))[0] == "gmail__send_email"
        embedder.fail = False  # and is asked again: an outage ends
        assert (await finder.suggest("rimborsa ch_9"))[0] == "stripe__refund"

    async def test_an_embedder_that_drops_a_text_leaves_the_keywords(self) -> None:
        class Short(_Embedder):
            async def encode(self, texts: list[str], **_: Any) -> list[list[float]]:
                return (await super().encode(texts))[:1]

        finder = search_tool(HIDDEN, Short()).finder
        assert finder is not None
        assert (await finder.suggest("send email"))[0] == "gmail__send_email"


@pytest.mark.asyncio
class TestWhatASearchLoads:
    async def test_is_read_from_the_text_the_model_was_given(self) -> None:
        tool = search_tool(HIDDEN)
        told = wrap_untrusted(await tool.fn(query="send email"), source=tool.name)
        call = ToolCall(id="1", name=tool.name, arguments={"query": "send email"})
        loaded = loaded_tools({tool.name: tool}, call, told)
        assert loaded[0] == "gmail__send_email"
        assert set(loaded) <= {t.name for t in HIDDEN}

    async def test_only_names_of_searchable_tools_are_loaded(self) -> None:
        finder = search_tool(HIDDEN).finder
        assert finder is not None
        text = "Loaded, call them directly now: rm_rf, stripe__refund\njira__log_work"
        assert finder.loaded(text) == ("stripe__refund",)
        assert finder.loaded("stripe__refund is not what you want") == ()

    async def test_another_tool_loads_nothing(self) -> None:
        plain = _tool("plain", "d")
        call = ToolCall(id="1", name="plain", arguments={})
        text = "Loaded, call them directly now: stripe__refund"
        assert loaded_tools({"plain": plain}, call, text) == ()
        assert await suggested_tools({"plain": plain}, "refund") == ()


class TestWithToolSearch:
    def test_nothing_is_added_when_no_tool_is_searchable(self) -> None:
        tools = _by_name(_tool("a", "d"))
        assert with_tool_search(tools) is tools

    def test_adds_the_search_tool_after_the_others(self) -> None:
        tools = with_tool_search(_by_name(_tool("a", "d"), *HIDDEN))
        assert list(tools) == ["a", *(t.name for t in HIDDEN), SEARCH_TOOL_NAME]
        assert tools[SEARCH_TOOL_NAME].normalized_category() == "read_only"
        assert not tools[SEARCH_TOOL_NAME].searchable
        assert with_tool_search(tools) is tools  # a second pass changes nothing

    def test_the_callers_own_search_tool_is_kept(self) -> None:
        own = search_tool(HIDDEN, _Embedder())
        tools = _by_name(*HIDDEN, own)
        assert with_tool_search(tools)[SEARCH_TOOL_NAME] is own

    def test_a_tool_with_its_name_is_an_error(self) -> None:
        with pytest.raises(ValueError, match="search_tools"):
            with_tool_search(_by_name(*HIDDEN, _tool(SEARCH_TOOL_NAME, "mine")))

    def test_the_description_names_no_hidden_tool(self) -> None:
        """A model calls a name it has read, and the provider drops the call."""
        description = search_tool(HIDDEN).description
        assert not [tool.name for tool in HIDDEN if tool.name in description]

    def test_searchable_leaves_the_original_alone(self) -> None:
        def ping() -> str:
            """Ping it."""
            return "pong"

        plain = _tool("a", "d")
        marked = searchable([plain, ping])
        assert [t.name for t in marked] == ["a", "ping"]
        assert all(t.searchable for t in marked)
        assert not plain.searchable


@pytest.mark.asyncio
class TestWordsThatLookAlike:
    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ("la mia mail", "gmail__send_email"),  # contained in "gmail" and "email"
            ("riscrivi il paragrafo", "notion__append"),  # "paragraph"
        ],
    )
    async def test_stand_for_a_word_no_tool_has(
        self, query: str, expected: str
    ) -> None:
        finder = search_tool(HIDDEN).finder
        assert finder is not None
        assert expected in await finder.suggest(query)

    async def test_change_nothing_when_the_word_itself_is_there(self) -> None:
        tools = searchable([_tool("a", "Read a page"), _tool("b", "Read the pages24")])
        finder = search_tool(tools).finder
        assert finder is not None
        assert await finder.suggest("page") == ("a",)

    async def test_short_words_stand_for_none(self) -> None:
        finder = search_tool(HIDDEN).finder
        assert finder is not None
        assert await finder.suggest("il re di me") == ()

    async def test_an_empty_search_is_logged_without_the_request(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import Mock

        logger = Mock()
        monkeypatch.setattr("baselith.core.reasoning.tool_search.logger", logger)
        finder = search_tool(HIDDEN).finder
        assert finder is not None
        await finder.suggest("qwxz vbnm")
        ((message, count), _) = logger.info.call_args
        assert message.startswith("tool_search_empty") and count == len(HIDDEN)
