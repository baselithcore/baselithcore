"""Serve the application with in-memory retrieval, for load runs that include chat.

``python backend.py`` answers ``/v1/chat`` only with a vector store and an
embedding model behind it - a Qdrant, and a ~1 GiB model download. A load smoke
that wants chat in it, against a model stub, cannot have those. This launcher is
``backend.py`` with exactly that one difference: the retrieval seam is swapped for
the in-memory stand-in of :mod:`benchmarks._retrieval` *before* the app is built.
Everything else - auth, the rate limiter, Redis, Postgres, the orchestrator, the
LLM provider path - is the real thing, configured as usual::

    python -m benchmarks.fake_llm --port 8099 &
    LLM_PROVIDER=openai LLM_API_KEY=x LLM_API_BASE=http://127.0.0.1:8099/v1 \\
      python -m benchmarks.serve --port 8000

It is a measurement tool, not a deployment: never run it anywhere that answers
real users (it answers every question from the same five canned passages).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

if not __package__:  # run by path: `python benchmarks/serve.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--redis-stand-in",
        action="store_true",
        help="answer Redis from memory (no server needed): for a local run without "
        "infrastructure; set CACHE_BACKEND=redis and a CACHE_REDIS_URL as well",
    )
    args = parser.parse_args(argv)

    from baselith.core.config.concurrency import share_cpu_threads

    share_cpu_threads()
    from benchmarks import _fake_redis, _retrieval

    _retrieval.install()
    if args.redis_stand_in:
        _fake_redis.install()

    import uvicorn

    from baselith.core.api.factory import create_app

    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
