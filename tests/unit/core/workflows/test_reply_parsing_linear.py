"""Reading a model reply or a template takes time in proportion to its length.

The replies and templates here are the shapes that made the previous patterns
scan the same run of blanks or braces again from each of its characters: 4,000
blanks inside a fence took over three seconds, on the event loop. The bound is
generous for a linear read, which takes a few milliseconds.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.agent.agent import _FENCE_RE as AGENT_FENCE
from baselith.core.agent.crew_hierarchical import _FENCE_RE as CREW_FENCE
from baselith.core.workflows._scope import TemplateError, render_template
from baselith.core.workflows.generator import _extract_yaml
from baselith.core.workflows.nodes_ai import _parse_json

pytestmark = [pytest.mark.unit]

SIZE = 64_000
BUDGET = 0.25
NODE: Any = SimpleNamespace(type=SimpleNamespace(value="llm"), id="n1")


def _json(text: str) -> Any:
    try:
        return _parse_json(NODE, text)
    except ValueError:
        return None


def _filter(text: str) -> Any:
    with pytest.raises(TemplateError):
        render_template("{{ a | " + text + " }}", {"a": 1})


@pytest.mark.parametrize(
    ("read", "text"),
    [
        (_json, "```" + " " * SIZE + "x"),
        (_json, "```json" + "\n" * SIZE + "x```"),
        (lambda t: AGENT_FENCE.sub("", t), "{" + " " * SIZE + "}"),
        (lambda t: CREW_FENCE.sub("", t), "{" + "\n" * SIZE + "}"),
        (_extract_yaml, "```yaml" + "\n" * SIZE + "x"),
        (lambda t: render_template(t, {}), "{" * SIZE),
        (lambda t: render_template(t, {}), "{{ a " * (SIZE // 5)),
        (_filter, "upper" + " " * SIZE + "!"),
    ],
    ids=[
        "json-blanks",
        "json-newlines",
        "agent-output",
        "crew-review",
        "yaml-newlines",
        "open-braces",
        "open-placeholders",
        "filter-blanks",
    ],
)
def test_a_long_run_is_read_once(read: Callable[[str], Any], text: str) -> None:
    started = time.perf_counter()
    read(text)
    assert time.perf_counter() - started < BUDGET


@pytest.mark.parametrize(
    "reply",
    [
        '{"a": 1}',
        '```json\n{"a": 1}\n```',
        '  ```JSON {"a": 1} ```\n',
        '```\n\n{"a": 1}\n\n```',
    ],
)
def test_json_is_read_with_or_without_a_fence(reply: str) -> None:
    assert _parse_json(NODE, reply) == {"a": 1}


@pytest.mark.parametrize("fence", [AGENT_FENCE, CREW_FENCE])
@pytest.mark.parametrize("reply", ['```json\n{"a": 1}\n```', '```{"a": 1}   \n ```'])
def test_a_fence_is_removed_with_the_blanks_around_it(fence: Any, reply: str) -> None:
    assert fence.sub("", reply) == '{"a": 1}'


def test_text_after_the_last_placeholder_is_kept() -> None:
    assert render_template("{{ a }}-{{ b }} {{ open", {"a": 1, "b": 2}) == "1-2 {{ open"
