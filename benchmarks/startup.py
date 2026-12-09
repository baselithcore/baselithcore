"""Cold-start probe: what it costs to get from ``python`` to a ready app.

Run it from the repository root::

    python -m benchmarks.startup                 # JSON on stdout
    python -m benchmarks.startup --pretty        # a short human table too
    python -m benchmarks.startup --provider openai   # a deployment on OpenAI

The parent spawns one fresh interpreter in a scratch directory with infra off
(``POSTGRES_ENABLED=false``, an empty Redis URL, ``APP_ENV=development``) and
reads back:

* ``import_factory_ms`` / ``modules_after_factory`` - ``import baselith.core.api.factory``;
* ``create_app_ms``;
* ``lifespan_ms`` and the per-step breakdown (``steps``: time, modules imported
  and call depth of every startup function, found by introspection);
* ``rss_mb`` at ready, ``threads``, ``modules_at_ready``;
* ``heavy_loaded`` - which of the heavy SDKs (openai, anthropic, torch, ...) a
  deployment on this default provider ends up holding in memory.

Module counts and the heavy-SDK set are deterministic and feed the bench
budget; every millisecond figure is indicative.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

if not __package__:  # run by path: `python benchmarks/startup.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from benchmarks._env import (
    HEAVY_SDKS,
    loaded,
    rss_mb,
    run_probe,
    write_result,
)

#: Default-provider environments the probe can emulate.
PROVIDERS: Mapping[str, Mapping[str, str]] = {
    "ollama": {},
    "openai": {
        "LLM_PROVIDER": "openai",
        "LLM_API_KEY": "sk-bench-not-a-real-key",
        "LLM_MODEL": "bench-model",
    },
}


def _child() -> None:
    """Runs inside the fresh interpreter; writes its measurements and exits."""
    out: dict[str, Any] = {"python": sys.version.split()[0]}
    t0 = time.perf_counter()

    from baselith.core.config.concurrency import share_cpu_threads

    share_cpu_threads()
    mods0 = len(sys.modules)
    from baselith.core.api.factory import create_app

    t1 = time.perf_counter()
    out["import_factory_ms"] = round((t1 - t0) * 1000, 1)
    out["modules_at_start"] = mods0
    out["modules_after_factory"] = len(sys.modules)
    out["heavy_after_factory"] = loaded(HEAVY_SDKS)

    app = create_app()
    t2 = time.perf_counter()
    out["create_app_ms"] = round((t2 - t1) * 1000, 1)
    out["modules_after_create_app"] = len(sys.modules)
    out["routes"] = len(app.routes)

    from benchmarks._lifespan_trace import StepRecorder

    recorder = StepRecorder()
    recorder.instrument()

    async def run() -> None:
        from baselith.core.api.lifespan import lifespan

        started = time.perf_counter()
        async with lifespan(app):
            ready = time.perf_counter()
            out["lifespan_ms"] = round((ready - started) * 1000, 1)
            out["modules_at_ready"] = len(sys.modules)
            out["heavy_loaded"] = loaded(HEAVY_SDKS)
            out["rss_mb"] = round(rss_mb(), 1)
            out["threads"] = threading.active_count()
            out["gc_objects"] = len(gc.get_objects())
            out["steps"] = recorder.report()
            await asyncio.sleep(0)
        out["shutdown_ms"] = round((time.perf_counter() - ready) * 1000, 1)

    asyncio.run(run())
    out["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    write_result(out)


def measure(
    provider: str = "ollama", *, extra_env: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Run the probe in a fresh subprocess and return its measurements."""
    env = dict(PROVIDERS[provider])
    env.update(extra_env or {})
    return run_probe("benchmarks.startup", extra_env=env)


def _pretty(result: Mapping[str, Any]) -> str:
    lines = [
        f"import factory   {result['import_factory_ms']:8.1f} ms   "
        f"{result['modules_after_factory']} modules",
        f"create_app       {result['create_app_ms']:8.1f} ms   {result['routes']} routes",
        f"lifespan         {result['lifespan_ms']:8.1f} ms   "
        f"{result['modules_at_ready']} modules at ready",
        f"RSS at ready     {result['rss_mb']:8.1f} MiB  {result['threads']} threads",
        f"heavy SDKs       {', '.join(result['heavy_loaded']) or '-'}",
        "lifespan steps (ms, +modules, depth):",
    ]
    for step in result["steps"]:
        indent = "  " * (step["depth"] + 1)
        lines.append(
            f"{indent}{step['step']:<{44 - 2 * step['depth']}} "
            f"{step['ms']:8.1f}  +{step['modules']}"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--provider", choices=sorted(PROVIDERS), default="ollama")
    parser.add_argument("--pretty", action="store_true", help="also print a table")
    args = parser.parse_args(argv)
    if args.child:
        _child()
        return 0
    result = measure(args.provider)
    result["provider"] = args.provider
    print(json.dumps(result, indent=2, sort_keys=True))
    if args.pretty:
        print(_pretty(result), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
