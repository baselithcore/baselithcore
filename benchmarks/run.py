#!/usr/bin/env python
"""
Microbenchmarks for BaselithCore request-path primitives.

Measures the throughput of the small, hot, in-process operations the framework
runs on nearly every request — prompt rendering, scope checks, webhook signing,
cursor pagination, per-tenant key derivation, field encryption, and JSON
serialization — plus the in-memory queues (event stream, webhook outbox) and the
workflow executor's per-step overhead on no-op nodes, durable and not. No
network, database, or LLM calls, so results are deterministic and reproducible
anywhere:

    python benchmarks/run.py            # human-readable table
    python benchmarks/run.py --markdown # Markdown table (for docs)
    python benchmarks/run.py --json     # machine-readable
    python benchmarks/run.py --only workflow   # cases whose name contains this

Numbers are single-machine and indicative — use them for relative comparison and
regression spotting, not as absolute guarantees. Reproduce on your own hardware.
The *deterministic* cost of a request (counts, not seconds) is measured by
``benchmarks/http_bench.py`` and gated by ``scripts/check_bench_budget.py``.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

if not __package__:  # run by path: `python benchmarks/run.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class Case(NamedTuple):
    """One benchmark: a callable, how many times to call it, and the work per call."""

    name: str
    fn: Callable[[], object]
    iterations: int
    units: int = 1  # operations one call performs (a batch, or the nodes of a graph)


def _bench(
    fn: Callable[[], object], iterations: int, units: int = 1
) -> tuple[float, float]:
    """Return (ops_per_sec, microseconds_per_op) for ``fn`` over ``iterations`` calls."""
    fn()  # warm up (imports, caches)
    start = time.perf_counter()
    for _ in range(iterations):
        fn()
    elapsed = time.perf_counter() - start
    ops = iterations * units
    ops_per_sec = ops / elapsed if elapsed > 0 else float("inf")
    us_per_op = (elapsed / ops) * 1_000_000 if ops else 0.0
    return ops_per_sec, us_per_op


def _cases() -> list[Case]:
    """Build the benchmark cases."""
    from baselith.core.api.pagination import paginate_sequence
    from baselith.core.auth.scopes import scope_satisfied
    from baselith.core.prompts.rendering import render_template
    from baselith.core.security.encryption import FieldEncryptor
    from baselith.core.tenancy.encryption import derive_tenant_key_material
    from baselith.core.webhooks.signing import build_signature_header
    from benchmarks import _async_cases as aio

    # Prompt rendering
    template = "Hello {{ name }}, welcome to {{ product }} ({{ tier }} tier)."
    variables = {"name": "Gio", "product": "BaselithCore", "tier": "pro"}

    # Scope matching
    granted = {"chat:*", "memory:read", "metrics:read"}

    # Webhook signing
    body = b'{"id":"evt_1","type":"chat.completed","data":{"k":"v"}}'

    # Pagination
    seq = list(range(1000))

    # Field encryption (build once; bench encrypt+decrypt roundtrip)
    enc = FieldEncryptor.from_keys({"k1": "a-strong-operator-passphrase"}, "k1")

    def _encrypt_roundtrip() -> None:
        enc.decrypt(enc.encrypt("sensitive-field-value"))

    # JSON serialization (the framework's codec vs plain stdlib) on a representative payload
    from baselith.core.utils import jsoncodec

    payload = {"answer": "x" * 200, "sources": [{"id": i} for i in range(20)]}

    stream_op, stream_units = aio.event_stream_case()
    outbox_op, outbox_units = aio.outbox_case()
    plain_op, nodes = aio.workflow_case(durable=False)
    durable_op, _ = aio.workflow_case(durable=True)

    return [
        Case(
            "prompt render ({{var}})",
            lambda: render_template(template, variables),
            200_000,
        ),
        Case(
            "scope match (wildcard)",
            lambda: scope_satisfied(granted, "chat:write"),
            1_000_000,
        ),
        Case(
            "webhook HMAC sign",
            lambda: build_signature_header("whsec_x", body),
            200_000,
        ),
        Case(
            "cursor paginate (1k seq)",
            lambda: paginate_sequence(seq, limit=50),
            200_000,
        ),
        Case(
            "per-tenant key derive (HKDF)",
            lambda: derive_tenant_key_material("base", "t"),
            50_000,
        ),
        Case("field encrypt+decrypt (AES-GCM)", _encrypt_roundtrip, 100_000),
        Case("JSON codec dumps", lambda: jsoncodec.dumps(payload), 200_000),
        Case("stdlib json.dumps", lambda: json.dumps(payload), 200_000),
        Case(
            "event stream append+read+ack (in-memory)",
            aio.sync_case(stream_op),
            200,
            stream_units,
        ),
        Case(
            "webhook outbox enqueue+claim+complete (in-memory)",
            aio.sync_case(outbox_op),
            200,
            outbox_units,
        ),
        Case(
            f"workflow step, no-op node ({nodes}-node run, non-durable)",
            aio.sync_case(plain_op),
            400,
            nodes,
        ),
        Case(
            f"workflow step, no-op node ({nodes}-node run, durable)",
            aio.sync_case(durable_op),
            100,
            nodes,
        ),
    ]


def main(argv: list[str]) -> int:
    markdown = "--markdown" in argv
    as_json = "--json" in argv
    only = argv[argv.index("--only") + 1].lower() if "--only" in argv else ""
    results: list[tuple[str, float, float]] = []
    for case in _cases():
        if only and only not in case.name.lower():
            continue
        ops, us = _bench(case.fn, case.iterations, case.units)
        results.append((case.name, ops, us))

    if as_json:
        print(
            json.dumps(
                [
                    {"name": n, "ops_per_sec": round(o, 1), "us_per_op": round(u, 3)}
                    for n, o, u in results
                ],
                indent=2,
            )
        )
    elif markdown:
        print("| Operation | Throughput (ops/sec) | Latency (µs/op) |")
        print("| --------- | -------------------: | --------------: |")
        for name, ops, us in results:
            print(f"| {name} | {ops:,.0f} | {us:.3f} |")
    else:
        width = max(len(n) for n, _, _ in results)
        print(f"{'Operation':<{width}}  {'ops/sec':>14}  {'µs/op':>10}")
        print("-" * (width + 28))
        for name, ops, us in results:
            print(f"{name:<{width}}  {ops:>14,.0f}  {us:>10.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
