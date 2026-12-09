"""Profile a stretch of requests: pyinstrument when it is installed, else cProfile.

Neither is a project dependency. ``pyinstrument`` is the better read for async
code (a statistical call tree that follows ``await``); ``cProfile`` is the
standard-library fallback, so ``--profile`` always prints something.
"""

from __future__ import annotations

import cProfile
import io
import pstats
from collections.abc import Awaitable, Callable


async def profile_requests(once: Callable[[], Awaitable[object]], n: int = 200) -> str:
    """Run ``once`` ``n`` times under a profiler and return the text report."""
    try:
        from pyinstrument import Profiler
    except ImportError:
        pass
    else:
        profiler = Profiler(async_mode="enabled")
        profiler.start()
        for _ in range(n):
            await once()
        profiler.stop()
        return f"pyinstrument, {n} requests\n" + profiler.output_text(
            unicode=False, color=False
        )

    profile = cProfile.Profile()
    profile.enable()
    for _ in range(n):
        await once()
    profile.disable()
    out = io.StringIO()
    pstats.Stats(profile, stream=out).sort_stats("cumulative").print_stats(40)
    return f"cProfile (pyinstrument is not installed), {n} requests\n" + out.getvalue()
