"""Run independent startup probes concurrently, report failures in a fixed order.

The startup health checks used to run one after another: PostgreSQL probe,
row-level-security posture, Redis ping, Redis eviction policy, schema revision,
LLM preflight. They are independent *chains* — the Redis ping does not need the
database, nor the LLM probe either — so with a degraded infrastructure their
timeouts added up (10 s + 10 s + 5 s + 5 s + 2 s per endpoint) when only the
longest chain needed to be waited for.

Concurrency must not change what a failed boot says. Several of these checks
refuse to start the process (a role that bypasses row-level security, a schema
behind the packaged head, an LLM preflight in strict mode), and an operator who
fixes the first reported error and redeploys expects the *next* one, not a
different one chosen by whichever probe happened to answer first. So the
awaitables are given in **precedence order**, which is the order the checks ran
in before, and the exception raised is always the first-listed one that failed,
whatever the timing. A failure also cancels the lower-precedence work that is
still running, since its outcome can no longer be the one reported.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Sequence

__all__ = ["run_in_precedence"]


async def run_in_precedence(*awaitables: Awaitable[object]) -> None:
    """Run *awaitables* concurrently; raise the failure of the first-listed one.

    Args:
        *awaitables: Independent checks, highest precedence first. Each one that
            must not abort startup handles its own errors; whatever escapes is
            treated as a refusal to start.

    Raises:
        BaseException: The exception of the earliest-listed awaitable that
            failed (a later one that failed sooner is discarded). Lower-priority
            awaitables still running at that point are cancelled.
    """
    tasks = [asyncio.ensure_future(a) for a in awaitables]
    try:
        for index, task in enumerate(tasks):
            try:
                await task
            except BaseException:
                # Lower precedence: whatever these would report is moot now.
                await _cancel(tasks[index + 1 :])
                raise
    finally:
        # Reached with live tasks only when the caller itself was cancelled.
        await _cancel(tasks)


async def _cancel(tasks: Sequence[asyncio.Future[object]]) -> None:
    """Cancel *tasks* and wait for them, discarding their outcome.

    Results are collected so a failure nobody will read is not reported by the
    event loop as an un-retrieved exception.
    """
    pending = [task for task in tasks if not task.done()]
    for task in pending:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
