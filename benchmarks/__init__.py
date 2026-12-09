"""Measurement harness for BaselithCore (offline, deterministic where it counts).

The modules here make a performance change falsifiable:

* :mod:`benchmarks.startup` - import / ``create_app()`` / lifespan cost, RSS and
  the heavy SDKs a deployment loads, measured in a fresh subprocess.
* :mod:`benchmarks.http_bench` - an in-process ASGI driver that reports latency
  and, more importantly, **deterministic per-request counters** (log records,
  spans, Redis round trips, thread hops, modules imported).
* :mod:`benchmarks.fake_llm` - a stub OpenAI-compatible server (streaming SSE,
  deterministic token count and inter-token delay) the driver points the real
  provider path at.
* :mod:`benchmarks.run` - request-path microbenchmarks plus the queue and
  workflow cases.

``benchmarks/baseline.json`` freezes the deterministic counts;
``scripts/check_bench_budget.py`` is the ratchet over them. Wall-clock numbers
are indicative only and are never gated.
"""

from __future__ import annotations

__all__: list[str] = []
