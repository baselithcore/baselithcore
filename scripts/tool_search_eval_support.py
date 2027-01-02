"""Recall of the tool search over a labelled set of requests, per language.

The corpus is ``evals/tool_search/``: a catalogue of tools described in English, the
same requests in every language, and the number found in each
(``floors.yaml``). It runs inside ``scripts/run_regression_evals.py``: no model, no
network. It measures the ranking by keyword, which is what an agent uses when it
is given no embedder; what a model then does with the tools it is shown is another
question.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


class ToolSearchEvalError(ValueError):
    """The corpus cannot be used."""


@dataclass(frozen=True)
class LanguageRecall:
    """What the search found for the requests of one language.

    Attributes:
        language: The language code.
        found: Requests with a right tool among those returned.
        total: Requests asked.
        empty: Requests that returned no tool at all.
        missed: Ids of the requests not found.
    """

    language: str
    found: int
    total: int
    empty: int
    missed: tuple[str, ...]

    @property
    def recall(self) -> float:
        """``found`` as a share of ``total``."""
        return self.found / self.total

    def to_dict(self) -> dict[str, Any]:
        """The figures, for the JSON report."""
        return {
            "recall_at_8": round(self.recall, 4),
            "found": self.found,
            "total": self.total,
            "empty": self.empty,
            "missed": list(self.missed),
        }


def _entries(path: Path, fields: tuple[str, ...]) -> list[dict[str, Any]]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ToolSearchEvalError(f"{path}: {exc}") from exc
    if not isinstance(data, list) or not data:
        raise ToolSearchEvalError(f"{path}: expected a list of entries")
    for entry in data:
        if not isinstance(entry, dict) or any(not entry.get(f) for f in fields):
            raise ToolSearchEvalError(f"{path}: {entry!r} needs {', '.join(fields)}")
    return data


def load_catalog(directory: Path) -> list[Any]:
    """The tools of ``catalog.yaml``, searchable."""
    from baselith.core.reasoning.react_types import ToolDefinition
    from baselith.core.reasoning.tool_search import searchable

    return searchable(
        ToolDefinition(
            name=entry["name"],
            fn=lambda **_: None,
            description=entry["description"],
            parameters={
                "type": "object",
                "properties": {name: {} for name in entry.get("arguments", [])},
            },
        )
        for entry in _entries(directory / "catalog.yaml", ("name", "description"))
    )


def load_requests(directory: Path, tools: set[str]) -> dict[str, list[dict[str, Any]]]:
    """The requests of every ``requests_*.yaml``, by language.

    Raises:
        ToolSearchEvalError: A request names an unknown tool or repeats an id, or
            the languages do not ask the same things.
    """
    requests: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for path in sorted(directory.glob("requests_*.yaml")):
        for entry in _entries(path, ("id", "language", "request", "tools")):
            unknown = set(entry["tools"]) - tools
            if unknown:
                raise ToolSearchEvalError(f"{path}: {entry['id']}: no tool {unknown}")
            requests[entry["language"]].append(entry)
    asked = {
        language: sorted((e["id"], sorted(e["tools"])) for e in entries)
        for language, entries in requests.items()
    }
    for language, ids in asked.items():
        if len({i for i, _ in ids}) != len(ids) or ids != next(iter(asked.values())):
            raise ToolSearchEvalError(
                f"{directory}: the requests in {language!r} are not those of the "
                "other languages, so their figures would not compare"
            )
    if not requests:
        raise ToolSearchEvalError(f"{directory}: no requests_*.yaml")
    return dict(requests)


def load_floors(directory: Path) -> dict[str, int]:
    """Requests that must be found, by language."""
    path = directory / "floors.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return {str(k): int(v) for k, v in data["found"].items()}
    except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError) as exc:
        raise ToolSearchEvalError(f"{path}: {exc!r}") from exc


def measure(directory: Path, embedder: Any | None = None) -> list[LanguageRecall]:
    """Ask every request and count the right tools found.

    Args:
        directory: The corpus.
        embedder: Rank by meaning with it instead of by keyword. For a comparison
            by hand: the floors are those of the keyword ranking.
    """
    from baselith.core.reasoning.tool_search import search_tool

    tools = load_catalog(directory)
    requests = load_requests(directory, {tool.name for tool in tools})
    finder = search_tool(tools, embedder).finder
    assert finder is not None

    async def _ask() -> list[LanguageRecall]:
        measured = []
        for language, entries in requests.items():
            returned = [await finder.suggest(e["request"]) for e in entries]
            missed = tuple(
                entry["id"]
                for entry, names in zip(entries, returned, strict=True)
                if not set(names) & set(entry["tools"])
            )
            measured.append(
                LanguageRecall(
                    language=language,
                    found=len(entries) - len(missed),
                    total=len(entries),
                    empty=sum(not names for names in returned),
                    missed=missed,
                )
            )
        return measured

    return asyncio.run(_ask())


def check_recall(measured: list[LanguageRecall], floors: dict[str, int]) -> list[str]:
    """What is wrong with ``measured``: below its floor, above it, or without one."""
    problems = []
    for recall in measured:
        floor = floors.get(recall.language)
        figure = f"{recall.language}: {recall.found} of {recall.total} requests found"
        if floor is None:
            problems.append(f"{figure}, and floors.yaml has no floor for it")
        elif recall.found < floor:
            problems.append(f"{figure}, fewer than the {floor} of floors.yaml")
        elif recall.found > floor:
            problems.append(
                f"{figure}, more than the {floor} of floors.yaml: raise it there, or "
                "the gain can be lost unnoticed"
            )
    gone = set(floors) - {recall.language for recall in measured}
    problems += [f"{language}: a floor with no requests" for language in sorted(gone)]
    return problems
