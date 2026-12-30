"""The in-process agent executor."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from baselith.core.optimization.refinement import Surface, agent_executor
from baselith.core.services.llm.messages import Message

SURFACE = Surface(always_on=("system_prompt", "guardrails"))


@dataclass
class _Result:
    text: str
    messages: list[Message] = field(default_factory=list)


class _FakeAgent:
    def __init__(self, system_prompt: str) -> None:
        self.system_prompt = system_prompt

    async def run(self, prompt: str) -> _Result:
        return _Result(
            text=f"[{self.system_prompt}] {prompt}",
            messages=[Message.user(prompt), Message.assistant("done")],
        )


async def test_each_run_builds_a_fresh_agent_from_the_bundle():
    built: list[str] = []

    def build(bundle: Mapping[str, str]) -> Any:
        prompt = SURFACE.always_on_text(bundle)
        built.append(prompt)
        return _FakeAgent(prompt)

    execute = agent_executor(build)
    execution = await execute(
        {"system_prompt": "Be exact.", "guardrails": "Never guess."}, "sum it"
    )

    assert built == ["Be exact.\n\nNever guess."]
    assert execution.output == "[Be exact.\n\nNever guess.] sum it"
    assert "user: sum it" in execution.trajectory
    assert "assistant: done" in execution.trajectory
