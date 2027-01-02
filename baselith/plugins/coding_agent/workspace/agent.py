"""The agent side of a repository fix: stage, run, choose verified or unverified.

Kept out of :mod:`baselith.plugins.coding_agent.agent` so each module stays small; every function takes
the :class:`~baselith.plugins.coding_agent.agent.CodingAgent` it works for.
"""

from __future__ import annotations

import json
import shutil
from typing import TYPE_CHECKING, Any

from baselith.plugins.coding_agent.llm import ask_typed
from baselith.plugins.coding_agent.runner.durable import (
    coding_scope,
    digest,
    durable_ask,
    durable_tests,
)
from baselith.plugins.coding_agent.runner.gate import gated_run
from baselith.plugins.coding_agent.runner.harness import (
    TestReport,
    new_run_key,
    parse_run,
    screen_texts,
)
from baselith.plugins.coding_agent.workspace import Workspace, WorkspaceResult
from baselith.plugins.coding_agent.workspace.flow import (
    missing_module,
    unverified,
    verified,
)
from baselith.plugins.coding_agent.workspace.harness import (
    WORK_DIR,
    WORKSPACE_MAX_BYTES,
    build_workspace_script,
    stage,
)
from baselith.plugins.coding_agent.workspace.prompts import (
    WORKSPACE_SYSTEM_PROMPT,
    module_path,
)

if TYPE_CHECKING:
    from baselith.plugins.coding_agent.agent import CodingAgent


async def run_workspace_tests(
    agent: CodingAgent, ws: Workspace, code: str, tests: str
) -> TestReport:
    """Run ``tests`` against the workspace with ``code`` as the target, in the sandbox.

    Every file that runs is screened first, context files included: a repository file is code
    under test as much as the fix is.
    """
    refused = screen_texts([*ws.files.values(), code, tests])
    if refused is not None:
        return TestReport(
            problem=f"refused before running: {refused}", reason="refused"
        )

    async def sandboxed(args: dict[str, Any]) -> TestReport:
        try:
            host = stage(
                {**ws.files, ws.target: args["code"], ws.test_path: args["tests"]}
            )
        except ValueError as exc:
            return TestReport(problem=str(exc), reason="refused")
        try:
            key = new_run_key()
            script = build_workspace_script(ws.test_path, ws.roots, key=key)
            return parse_run(
                await agent._execute_code(script, mounts={host: WORK_DIR}), key
            )
        finally:
            shutil.rmtree(host, ignore_errors=True)

    return await gated_run(
        {
            "code": code,
            "tests": tests,
            "target": ws.target,
            "test_path": ws.test_path,
            "files": sorted(ws.files),
        },
        sandboxed,
    )


async def ask_workspace(agent: CodingAgent, prompt: str, model: Any) -> Any:
    """A typed answer under the workspace system prompt."""
    return await ask_typed(
        await agent._get_llm(),
        prompt,
        model,
        ask_text=agent._ask_llm,
        system=WORKSPACE_SYSTEM_PROMPT,
    )


async def workspace_result(
    agent: CodingAgent, ws: Workspace, problem: str, lang: str
) -> WorkspaceResult:
    """Verified when the workspace can run in the sandbox, unverified (with why) otherwise.

    With a checkpoint in context every answer and sandbox run (the import probe included) is
    a recorded step, so a resumed run replays them instead of paying for them again.
    """
    scope = coding_scope(
        "fix_workspace",
        {
            "language": lang,
            "target": ws.target,
            "test_path": ws.test_path,
            "files": digest(json.dumps(ws.files, sort_keys=True)),
            "problem": digest(problem),
        },
    )

    async def _ask(prompt: str, model: Any) -> Any:
        return await ask_workspace(agent, prompt, model)

    async def ask(prompt: str, model: Any) -> Any:
        return await durable_ask(scope, prompt, model, _ask)

    async def run_tests(code: str, tests: str) -> TestReport:
        async def _run(c: str, t: str) -> TestReport:
            return await run_workspace_tests(agent, ws, c, t)

        return await durable_tests(scope, code, tests, _run)

    if lang != "python":
        return await unverified(ask, ws, problem, lang, "language")
    if sum(len(t.encode("utf-8")) for t in ws.files.values()) > WORKSPACE_MAX_BYTES:
        return await unverified(ask, ws, problem, lang, "too_large")
    if getattr(await agent._get_sandbox(), "provider", "docker") == "sbx":
        return await unverified(ask, ws, problem, lang, "sandbox_unavailable")
    target = module_path(ws.target, ws.roots)
    # The probe asserts something: a passing test that checks nothing is never verified.
    probe = await run_tests(
        ws.files[ws.target],
        f"import {target} as _target\n\n\ndef test_imports():\n"
        f"    assert _target.__name__ == {target!r}\n",
    )
    if missing_module(probe, ws) is not None:
        return await unverified(ask, ws, problem, lang, "missing_dependency")
    if not probe.green:
        # The target does not import in the sandbox as it is (a screened context file, a
        # local import that fails, a file that is not a module): no test run can pass.
        return await unverified(ask, ws, problem, lang, "probe_failed")
    return await verified(ask, run_tests, ws, problem, lang, agent.max_fix_attempts)


__all__ = ["ask_workspace", "run_workspace_tests", "workspace_result"]
