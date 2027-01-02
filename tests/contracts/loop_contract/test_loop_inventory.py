"""Every loop that calls a model or a tool is in the matrix, or is explained.

A new loop is easy to write and easy to forget here. These tests find it by the
shape of its code, so it cannot be added without somebody deciding whether it
owes the guarantees.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from .matrix import LOOPS
from .other_loops import OTHER_LOOPS
from .scanner import find_loops

pytestmark = pytest.mark.contract

ROOT = Path(__file__).resolve().parents[3]
IN_MATRIX = frozenset(site for loop in LOOPS for site in loop.sites)
EXPLAINED = [site for sites in OTHER_LOOPS.values() for site in sites]


@pytest.fixture(scope="module")
def found() -> set[str]:
    return find_loops(ROOT)


def test_every_loop_is_in_the_matrix_or_explained(found: set[str]) -> None:
    unknown = sorted(found - IN_MATRIX - set(EXPLAINED))

    assert not unknown, (
        "New loop(s) that call a model or a tool:\n  "
        + "\n  ".join(unknown)
        + "\nAn agent's loop needs a row in tests/contracts/loop_contract (and in "
        "mkdocs-site/docs/architecture/execution-loop-contract.md). Any other loop "
        "goes in other_loops.py, under the reason it is not one."
    )


def test_no_entry_outlives_its_loop(found: set[str]) -> None:
    gone = sorted((IN_MATRIX | set(EXPLAINED)) - found)

    assert not gone, "No such loop any more; move or remove: " + ", ".join(gone)


def test_a_loop_has_one_place() -> None:
    assert len(EXPLAINED) == len(set(EXPLAINED))
    assert not IN_MATRIX & set(EXPLAINED)


_NEW_LOOPS = {
    "asks a model until it is satisfied": """
        async def think(llm):
            while True:
                answer = await llm.generate_messages([])
                if answer.text:
                    return answer
    """,
    "gates and runs a list of tools": """
        from baselith.core.orchestration.enforcement import enforce_tool_invocation

        async def act(calls, tools, context):
            for call in calls:
                await enforce_tool_invocation(context, call.name, "mutating")
                await tools[call.name](**call.arguments)
    """,
    "goes through a helper of another module": """
        from baselith.core.helper import ask

        async def think(llm):
            return [await ask(llm, n) for n in range(3)]
    """,
    "goes through a method of a mixin": """
        from baselith.core.mixin import Asking

        class Thinker(Asking):
            async def think(self):
                for _ in range(3):
                    await self._ask_once()
    """,
    "awaits a callable it was given": """
        async def think(step):
            for n in range(3):
                await step(n)
    """,
    "runs another agent again and again": """
        async def think(agents):
            for agent in agents:
                await agent.run("q")
    """,
    "calls itself": """
        async def think(llm, depth=0):
            answer = await llm.generate_response("q")
            return answer if depth > 3 else await think(llm, depth + 1)
    """,
    "starts its turns together": """
        import asyncio

        async def think(llm):
            await asyncio.gather(*(llm.generate_response(str(n)) for n in range(3)))
    """,
    "hands its work to the retry loop": """
        from baselith.core.loops import EngineeredLoop

        async def think(act, verify):
            return await EngineeredLoop(act, verify).run("q")
    """,
}


@pytest.mark.parametrize("code", _NEW_LOOPS.values(), ids=_NEW_LOOPS.keys())
def test_a_new_loop_is_found(code: str, tmp_path: Path) -> None:
    core = tmp_path / "baselith" / "core"
    core.mkdir(parents=True)
    (core / "helper.py").write_text(
        "async def ask(llm, n):\n    return await llm.generate_response(str(n))\n"
    )
    (core / "mixin.py").write_text(
        "class Asking:\n"
        "    async def _ask_once(self):\n"
        "        return await self.llm.generate_response('q')\n"
    )
    (core / "new_loop.py").write_text(textwrap.dedent(code))

    unknown = find_loops(tmp_path) - IN_MATRIX - set(EXPLAINED)

    assert len(unknown) == 1
    assert unknown.pop().startswith("baselith/core/new_loop.py::")


def test_code_that_repeats_no_call_is_left_alone(tmp_path: Path) -> None:
    core = tmp_path / "baselith" / "core"
    core.mkdir(parents=True)
    (core / "plain.py").write_text(
        textwrap.dedent(
            """
            async def once(llm, parts):
                prompt = "".join(part.strip() for part in parts)
                return await llm.generate_response(prompt)

            async def forward(provider, prompt):
                return await once(provider, [prompt])
            """
        )
    )

    assert find_loops(tmp_path) == set()
