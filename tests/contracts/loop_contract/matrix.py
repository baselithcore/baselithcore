"""The matrix: every loop, every guarantee, and the exceptions known today."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from . import hosts, many_agents, single_agent
from .guarantees import GUARANTEES, Guarantee
from .loop import Loop

LOOPS: tuple[Loop, ...] = (*single_agent.LOOPS, *many_agents.LOOPS, *hosts.LOOPS)
EXCEPTIONS_PATH = Path(__file__).with_name("known_exceptions.json")


@dataclass(frozen=True)
class Cell:
    """One guarantee asked of one loop, in one case."""

    loop: Loop
    guarantee: Guarantee
    case: str

    @property
    def key(self) -> str:
        return f"{self.loop.name}/{self.guarantee.name}/{self.case}"


CELLS: tuple[Cell, ...] = tuple(
    Cell(loop, guarantee, case)
    for loop in LOOPS
    for guarantee in GUARANTEES
    if guarantee.name not in loop.not_applicable
    for case in guarantee.cases(loop)
)


def known_exceptions() -> dict[str, dict[str, str]]:
    """Cell key to why it does not hold, and what would make it hold."""
    entries: dict[str, dict[str, str]] = json.loads(
        EXCEPTIONS_PATH.read_text(encoding="utf-8")
    )["exceptions"]
    return entries


def table() -> list[str]:
    """The matrix as the lines of the documentation's Markdown table."""
    broken = {key.rpartition("/")[0] for key in known_exceptions()}
    names = [guarantee.name for guarantee in GUARANTEES]
    lines = [
        "| Loop | " + " | ".join(f"`{name}`" for name in names) + " |",
        "| --- |" + " :---: |" * len(names),
    ]
    for loop in LOOPS:
        marks = [
            "–"
            if name in loop.not_applicable
            else "**no**"
            if f"{loop.name}/{name}" in broken
            else "yes"
            for name in names
        ]
        lines.append(f"| `{loop.name}` | " + " | ".join(marks) + " |")
    return lines


def exceptions() -> list[str]:
    """The known exceptions as the lines of the documentation's list."""
    cases: dict[tuple[str, str, str], list[str]] = {}
    for key, entry in known_exceptions().items():
        loop, _, case = key.partition("/")
        cases.setdefault((loop, entry["because"], entry["until"]), []).append(case)
    if not cases:
        return ["None: every guarantee that applies to a loop holds."]
    return [
        f"- **`{loop}`** ({', '.join(f'`{case}`' for case in found)}). "
        f"{because} *Until {until}.*"
        for (loop, because, until), found in cases.items()
    ]
