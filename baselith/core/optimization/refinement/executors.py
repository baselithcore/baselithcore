"""Ready-made executors: how a bundle becomes one run of the task.

The refiner only needs ``(bundle, task) -> Execution``. Anything can stand
behind that — a crew, a workflow, a remote service. This module covers the
common case, the in-process :class:`~baselith.core.agent.Agent`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from baselith.core.agent.agent import Agent
from baselith.core.optimization.refinement.types import Execution, Executor
from baselith.core.services.llm.messages import render_as_prompt

__all__ = ["agent_executor"]


def agent_executor(build: Callable[[Mapping[str, str]], Agent[Any]]) -> Executor:
    """Run the task with the :class:`Agent` that ``build`` makes from a bundle.

    ``build`` decides what each component means — typically the always-on
    components joined into ``system_prompt`` (see
    :meth:`~baselith.core.optimization.refinement.types.Surface.always_on_text`)
    and the rest mapped onto tools or tool descriptions. A fresh agent is built
    for every run, so runs share no state.

    Args:
        build: ``bundle -> Agent``.

    Returns:
        An executor whose trajectory is the conversation the agent actually
        sent: its turns, its tool calls and the results that answered them.
    """

    async def execute(bundle: Mapping[str, str], task: str) -> Execution:
        result = await build(bundle).run(task)
        return Execution(
            output=result.text, trajectory=render_as_prompt(result.messages)
        )

    return execute
