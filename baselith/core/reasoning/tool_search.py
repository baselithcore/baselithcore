"""A search tool over the tools an agent is not shown.

An agent armed with every tool of every connected server sends all their
definitions with every model call: it pays for them each time, and a model picks
worse among many. A tool marked ``searchable`` is left out of what the model
reads; the agent gets ``search_tools`` instead, and what a search finds can be
called from the next model call on.

    from baselith.core.reasoning.tool_search import searchable

    agent = Agent(tools=[answer_faq, *searchable(everything_else)])

The tools that fit the request best are found before the first model call, and
shown from the start by a provider that has no search of its own.

The ranking is by keyword over each tool's name, description and argument names,
which only finds words the two have in common, or nearly (``documento`` finds
``document``): a request in another language than the descriptions still finds
little. ``evals/tool_search/`` measures how little, per language. Give
:func:`search_tool` an embedder and it ranks by meaning.

    hidden = searchable(everything_else)
    agent = Agent(tools=[answer_faq, *hidden, search_tool(hidden, embedder)])

This saves tokens and helps the model choose. It is not a permission: a hidden
tool still runs when it is called by name, through the same checks as any other.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from math import ceil
from typing import TYPE_CHECKING, Any, Final

from baselith.core.observability.logging import get_logger
from baselith.core.reasoning.react_types import ToolDefinition

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.memory.hybrid_search import BM25Index

__all__ = [
    "SEARCH_TOOL_NAME",
    "ToolCatalog",
    "search_tool",
    "searchable",
    "with_tool_search",
]

logger = get_logger(__name__)

#: Name of the tool the model searches with.
SEARCH_TOOL_NAME: Final = "search_tools"

#: Tools one search loads. Small models often settle for a near miss when the right
#: tool is not among them, and eight found it more often than five.
MAX_RESULTS: Final = 8

#: Times the words of a tool's name count, against once for its description.
_NAME_WEIGHT: Final = 2

#: Characters of a query that are read.
_MAX_QUERY_CHARS: Final = 1_000

#: A word no tool has stands for those that share this much of the longer one from
#: the start, or contain it. Shorter words than this many letters stand for none.
_ALIKE_SHARE: Final = 0.6
_ALIKE_LETTERS: Final = 4

#: Words of a query compared that way: each is, with every word of the tools.
_MAX_ALIKE: Final = 64

_FOUND: Final = "Loaded, call them directly now: "
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

# The hidden tools are not named here. Models were seen calling a tool they had
# only read the name of, which a provider drops because it was never offered.
_DESCRIPTION: Final = (
    "Search for a tool. You have many more tools than the ones listed here: call "
    "this first whenever a request needs a tool you do not see, before saying that "
    "you cannot do it. The tools it finds become available in your next step."
)


def searchable(
    tools: Iterable[Callable[..., Any] | ToolDefinition],
) -> list[ToolDefinition]:
    """The same tools, found through ``search_tools`` instead of always shown."""
    return [replace(ToolDefinition.of(tool), searchable=True) for tool in tools]


def search_tool(
    tools: Iterable[ToolDefinition], embedder: Any | None = None
) -> ToolDefinition:
    """The ``search_tools`` tool over the searchable ones among ``tools``.

    An agent adds one ranked by keyword on its own. Build it here to rank by
    meaning, with the ``embedder`` of :func:`baselith.core.nlp.get_embedder` or
    anything with an ``encode`` method.
    """
    hidden = {tool.name: tool for tool in tools if tool.searchable}
    return ToolCatalog(hidden, embedder).definition()


def with_tool_search(tools: dict[str, ToolDefinition]) -> dict[str, ToolDefinition]:
    """``tools``, plus ``search_tools`` when some of them are searchable.

    Nothing is added when the caller brought a search tool of their own
    (:attr:`ToolDefinition.finder`).

    Raises:
        ValueError: A tool of the caller is named ``search_tools``.
    """
    if not any(tool.searchable for tool in tools.values()):
        return tools
    if any(tool.finder is not None for tool in tools.values()):
        return tools
    if SEARCH_TOOL_NAME in tools:
        raise ValueError(
            f"a tool is named {SEARCH_TOOL_NAME!r}, the name of the tool that "
            "finds the searchable ones: rename it"
        )
    return {**tools, SEARCH_TOOL_NAME: search_tool(tools.values())}


class ToolCatalog:
    """The searchable tools of one agent, ranked by meaning or by keyword.

    Implements :class:`~baselith.core.reasoning.react_types.ToolFinder`.
    """

    def __init__(
        self, tools: Mapping[str, ToolDefinition], embedder: Any | None = None
    ) -> None:
        self._tools = dict(tools)
        self._embedder = embedder
        self._index: BM25Index | None = None
        self._vocabulary: frozenset[str] = frozenset()
        self._vectors: list[Any] | None = None

    async def search(self, query: str) -> tuple[str, ...]:
        """Names of the tools that match ``query``, best first.

        A tool named in the query comes first. When the embedder fails the
        ranking is by keyword.
        """
        query = query[:_MAX_QUERY_CHARS]
        if not self._tools or not query.strip():
            return ()
        named = [word for word in re.split(r"[\s,]+", query) if word in self._tools]
        ranked = await self._by_meaning(query) or self._by_keyword(query)
        found = tuple(dict.fromkeys([*named, *ranked]))[:MAX_RESULTS]
        if not found:
            # The model is about to say it cannot do it. Not the query: it is the
            # user's text.
            logger.info("tool_search_empty tools=%d", len(self._tools))
        return found

    async def suggest(self, request: str) -> tuple[str, ...]:
        """Names worth showing from the start of a run that answers ``request``."""
        return await self.search(request)

    def loaded(self, observation: str) -> tuple[str, ...]:
        """The names :meth:`definition`'s tool answered with, in order."""
        _, _, names = observation.partition(_FOUND)
        words = names.partition("\n")[0]
        return tuple(w for w in re.findall(r"[\w.-]+", words) if w in self._tools)

    def definition(self) -> ToolDefinition:
        """The tool the model searches with."""

        async def search_tools(query: str) -> str:
            found = await self.search(query)
            if not found:
                return "No tool matches. Search again with other words."
            return _FOUND + ", ".join(found)

        return ToolDefinition(
            name=SEARCH_TOOL_NAME,
            fn=search_tools,
            description=_DESCRIPTION,
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "What the tool should do, as keywords, for "
                        "example: send email",
                    }
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            category="read_only",
            finder=self,
        )

    async def _by_meaning(self, query: str) -> list[str]:
        if self._embedder is None:
            return []
        from baselith.core.nlp.roles import DOCUMENT, aencode, aencode_query
        from baselith.core.utils.similarity import cosine_similarity_many

        try:
            if self._vectors is None:
                texts = [
                    f"{' '.join(_words(tool.name))}: {tool.description}"
                    for tool in self._tools.values()
                ]
                self._vectors = list(await aencode(self._embedder, texts, DOCUMENT))
            wanted = next(iter(await aencode_query(self._embedder, [query])))
            scores = cosine_similarity_many(wanted, self._vectors)
            scored = list(zip(self._tools, scores, strict=True))
        except Exception as exc:
            logger.warning("tool_search_embedder_failed error=%s", exc)
            return []
        scored.sort(key=lambda pair: -pair[1])
        return [name for name, _ in scored[:MAX_RESULTS]]

    def _by_keyword(self, query: str) -> list[str]:
        if self._index is None:
            from baselith.core.memory.hybrid_search import BM25Index

            documents = {name: _document(tool) for name, tool in self._tools.items()}
            index = BM25Index()
            index.index(documents)
            self._index = index
            self._vocabulary = frozenset(" ".join(documents.values()).split())
        words = _words(query)
        known = [word for word in words if word in self._vocabulary]
        others = dict.fromkeys(word for word in words if word not in self._vocabulary)
        alike = [w for other in list(others)[:_MAX_ALIKE] for w in self._alike(other)]
        return [
            hit.doc_id
            for hit in self._index.search(" ".join([*known, *alike]), MAX_RESULTS)
        ]

    def _alike(self, word: str) -> list[str]:
        """The words of the tools that look like ``word``, which none of them has.

        Finds the same word in a related language and another form of it: what
        keywords alone miss, at no cost when they match.
        """
        if len(word) < _ALIKE_LETTERS:
            return []
        start = word[:_ALIKE_LETTERS]

        def _same_stem(known: str) -> bool:
            stem = ceil(_ALIKE_SHARE * max(len(word), len(known)))
            return known.startswith(start) and word[:stem] == known[:stem]

        return sorted(
            known
            for known in self._vocabulary
            if len(known) >= _ALIKE_LETTERS
            and (word in known or known in word or _same_stem(known))
        )


def _document(tool: ToolDefinition) -> str:
    properties = tool.json_schema().get("properties")
    arguments = " ".join(properties) if isinstance(properties, dict) else ""
    parts = [*[tool.name] * _NAME_WEIGHT, tool.description, arguments]
    return " ".join(word for part in parts for word in _words(part))


def _words(text: str) -> list[str]:
    """The words of ``text``: identifiers split, a plural as its singular."""
    from baselith.core.services.vectorstore.lexical import tokenize

    parts = (w for w in tokenize(_CAMEL_RE.sub(" ", text)) if w.isalnum())
    return [
        w[:-1] if len(w) > 3 and w[-1] == "s" and w[-2] != "s" else w for w in parts
    ]
