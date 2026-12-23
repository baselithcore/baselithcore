"""In-process HTTP benchmark: latency, and the counts that explain it.

Run from the repository root::

    python -m benchmarks.http_bench               # JSON on stdout
    python -m benchmarks.http_bench --markdown    # a table for a PR / the docs
    python -m benchmarks.http_bench --quick       # fewer iterations (smoke)
    python -m benchmarks.http_bench --redis none  # memory backends, no fake Redis

The application is driven **through its real ASGI stack with no socket** (see
:mod:`benchmarks._asgi`) after a real lifespan, with infra off: Postgres
disabled and Redis replaced by an in-process counting stand-in. ``/v1/chat``
and ``/v1/chat/stream`` run the real orchestrator and the real OpenAI provider
path against :mod:`benchmarks.fake_llm`, a stub server with a deterministic
token count and inter-token delay - so the framework is measured, not a model.

Per case it reports ``p50_ms`` / ``p99_ms`` and, for the streaming case, the
time to first token, tokens per second and total. **The counts are the point**:
for one request in steady state, how many log records, spans, Redis round
trips, DB calls, audit events and thread hops it costs, and how many modules it
imported (``first_request`` is the same measure on the very first call).
Wall-clock figures are indicative; the counts are deterministic and are what
``scripts/check_bench_budget.py`` ratchets.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import os
import statistics
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if not __package__:  # run by path: `python benchmarks/http_bench.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from benchmarks import _fake_redis, _retrieval
from benchmarks._asgi import Response, call, percentile
from benchmarks._env import API_KEY, fetch_json, run_probe, write_result
from benchmarks.fake_llm import StubConfig, running_stub

#: Routes tried, in order, for the authenticated case: the first that answers
#: 200 to an API key is used, so the case survives a route being renamed.
AUTHED_CANDIDATES = ("/api/plugins/frontend-manifest", "/v1/tenants/me")

#: The stub the counting mode talks to: quick, and the same every time.
COUNTS_STUB = StubConfig(tokens=16, delay_ms=0.5, first_token_ms=1.0)

_unique = itertools.count(1)


def fresh_chat_body() -> bytes:
    """A chat request nothing has asked before: it misses every answer cache."""
    n = next(_unique)
    return json.dumps(
        {
            "query": f"What does BaselithCore do for request number {n}?",
            "conversation_id": f"bench-{n}",
        }
    ).encode()


def repeated_chat_body() -> bytes:
    """The same question every time, each in a conversation of its own.

    A question repeated *inside* one conversation is not a repeated prompt: the
    earlier turns are part of it, so the answer cache rightly misses. That
    shape only looked cached while the history cache was dropping those turns.
    """
    return json.dumps(
        {
            "query": "What is BaselithCore?",
            "conversation_id": f"bench-repeat-{next(_unique)}",
        }
    ).encode()


@dataclass(frozen=True)
class Case:
    """One request shape to drive."""

    name: str
    method: str
    path: str
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes | Callable[[], bytes] = b""
    iterations: int = 300
    expect: int = 200
    llm: bool = False

    def payload(self) -> bytes:
        return self.body() if callable(self.body) else self.body


def cases(authed_path: str, *, chat: bool) -> list[Case]:
    """The request set. Chat cases are dropped with ``--no-chat``."""
    key = {"X-API-Key": API_KEY}
    out = [
        Case("health", "GET", "/health", iterations=400),
        Case("authed", "GET", authed_path, key, iterations=300),
        Case("unauth_401", "GET", authed_path, expect=401, iterations=200),
        Case(
            "bad_key_401",
            "GET",
            authed_path,
            {"X-API-Key": "z" * 48},
            expect=401,
            iterations=200,
        ),
    ]
    if chat:
        out += [
            Case(
                "chat",
                "POST",
                "/v1/chat",
                key,
                fresh_chat_body,
                iterations=30,
                llm=True,
            ),
            Case(
                "chat_cached",
                "POST",
                "/v1/chat",
                key,
                repeated_chat_body,
                iterations=200,
            ),
            Case(
                "chat_stream",
                "POST",
                "/v1/chat/stream",
                key,
                fresh_chat_body,
                iterations=30,
                llm=True,
            ),
        ]
    return out


def _llm_requests() -> int:
    """How many model calls the stub has served (0 when there is no stub)."""
    from urllib.parse import urlsplit

    base = os.environ.get("LLM_API_BASE", "")
    if not base:
        return 0
    parts = urlsplit(base)
    if parts.scheme != "http" or not parts.hostname:
        raise ValueError(f"LLM_API_BASE must be a plain http URL, got {parts.scheme!r}")
    stats: dict[str, Any] = fetch_json(
        parts.hostname, parts.port or 80, parts.path.removesuffix("/v1") + "/_stats"
    )
    return int(stats.get("requests", 0))


async def _one(app: Any, case: Case) -> Response:
    return await call(app, case.method, case.path, case.headers, case.payload())


async def _measure_case(
    app: Any, case: Case, counters: Any, scale: float, *, timed: bool
) -> dict[str, Any]:
    """Cold call, warm-up, a counting pass, then (when ``timed``) a timing pass."""
    before = counters.snapshot()
    llm_before = _llm_requests() if case.llm else 0
    first = await _one(app, case)
    cold = counters.delta(before, counters.snapshot())
    result: dict[str, Any] = {
        "status": first.status,
        "expected_status": case.expect,
        "first_request": {
            "modules_imported": cold["modules_imported"],
            "log_records": cold["log_records"],
        },
    }
    if case.llm:
        result["first_request"]["llm_calls"] = _llm_requests() - llm_before
    if first.status != case.expect:
        result["error"] = first.body_head.decode("utf-8", "replace")[:300]
        return result

    for _ in range(max(2, int(8 * scale)) if timed else 2):
        await _one(app, case)

    samples: list[dict[str, int]] = []
    llm_samples: list[int] = []
    _fake_redis.callers.clear()
    for _ in range(3):
        before = counters.snapshot()
        llm_mark = _llm_requests() if case.llm else 0
        await _one(app, case)
        samples.append(counters.delta(before, counters.snapshot()))
        if case.llm:
            llm_samples.append(_llm_requests() - llm_mark)
    # Per request: the three counted calls issued these commands, from here.
    result["redis_callers"] = [
        f"{n / 3:g} x {c}" for c, n in _fake_redis.callers.most_common(8)
    ]
    keys = sorted(samples[0])
    result["counts"] = {k: max(s[k] for s in samples) for k in keys}
    result["stable"] = all(s == samples[0] for s in samples)
    if case.llm:
        result["counts"]["llm_calls"] = max(llm_samples)
        result["stable"] = result["stable"] and len(set(llm_samples)) == 1

    if not timed:
        return result
    times: list[float] = []
    ttfts: list[float] = []
    tps: list[float] = []
    for _ in range(max(5, int(case.iterations * scale))):
        resp = await _one(app, case)
        times.append(resp.total_ms)
        if resp.ttft_ms:
            ttfts.append(resp.ttft_ms)
            if resp.tokens_per_s:
                tps.append(resp.tokens_per_s)
    result.update(
        n=len(times),
        p50_ms=round(statistics.median(times), 3),
        p99_ms=round(percentile(times, 99), 3),
        bytes=first.size,
    )
    if ttfts:
        result["ttft_p50_ms"] = round(statistics.median(ttfts), 2)
        result["ttft_p99_ms"] = round(percentile(ttfts, 99), 2)
        result["tokens_per_s_p50"] = round(statistics.median(tps), 1) if tps else 0.0
        result["total_p50_ms"] = result["p50_ms"]
        result["data_frames"] = first.data_frames
        result["tokens_per_response"] = first.tokens
    return result


async def _drive(
    redis: str, chat: bool, scale: float, *, timed: bool, profile: str | None = None
) -> dict[str, Any]:
    from benchmarks import _counters

    out: dict[str, Any] = {"redis": redis, "cases": {}}
    if chat:
        _retrieval.install()
        out["retrieval"] = "in-memory stand-in (embedder, reranker, vector search)"
    from baselith.core.api.factory import create_app
    from baselith.core.api.lifespan import lifespan

    _counters.install_application_counters()
    app = create_app()
    async with lifespan(app):
        authed = AUTHED_CANDIDATES[0]
        for candidate in AUTHED_CANDIDATES:
            probe = await call(app, "GET", candidate, {"X-API-Key": API_KEY})
            if probe.status == 200:
                authed = candidate
                break
        out["authed_path"] = authed
        for case in cases(authed, chat=chat):
            _fake_redis.reset_store()
            out["cases"][case.name] = await _measure_case(
                app, case, _counters, scale, timed=timed
            )
            out["cases"][case.name]["path"] = case.path
        if profile:
            from benchmarks._profile import profile_requests

            chosen = next(c for c in cases(authed, chat=chat) if c.name == profile)
            out["profile"] = await profile_requests(lambda: _one(app, chosen))
        out["unknown_redis_scripts"] = sorted(_fake_redis.UNKNOWN_SCRIPTS)
        out["counters_installed"] = list(_counters.installed)
    return out


def _child(args: argparse.Namespace) -> None:
    sys.stdout.flush()
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)  # the application's log stream is not the result
    from benchmarks import _counters

    _counters.install(fake_redis=args.redis == "fake")
    from baselith.core.config.concurrency import share_cpu_threads

    share_cpu_threads()
    t0 = time.perf_counter()
    result = asyncio.run(
        _drive(
            args.redis,
            not args.no_chat,
            0.25 if args.quick else 1.0,
            timed=not args.counts,
            profile=args.profile,
        )
    )
    result["driver_s"] = round(time.perf_counter() - t0, 1)
    write_result(result)


def measure(
    *,
    redis: str = "fake",
    chat: bool = True,
    quick: bool = False,
    counts_only: bool = False,
    profile: str | None = None,
    stub: StubConfig | None = None,
) -> dict[str, Any]:
    """Run the benchmark in a fresh subprocess against a fresh stub server.

    ``counts_only`` skips every timing loop and answers from a fast stub: it is
    the few-second mode the bench-budget gate uses, since counts do not depend
    on how long a model takes.
    """
    extra: dict[str, str] = {
        "RATE_LIMIT_USER_PER_MINUTE": "1000000000",
        "RATE_LIMIT_ADMIN_PER_MINUTE": "1000000000",
        "AUTH_FAILURE_LIMIT_PER_MINUTE": "1000000000",
    }
    if redis == "fake":
        extra.update(
            {
                "CACHE_BACKEND": "redis",
                "CACHE_REDIS_URL": "redis://bench.invalid:6379/1",
            }
        )
    argv = (
        (["--profile", profile] if profile else [])
        + ["--redis", redis]
        + (["--no-chat"] if not chat else [])
        + (["--quick"] if quick else [])
        + (["--counts"] if counts_only else [])
    )
    cfg = stub or (COUNTS_STUB if counts_only else StubConfig())
    with running_stub(cfg) as srv:
        extra.update(srv.environment())
        result = run_probe("benchmarks.http_bench", argv, extra_env=extra, timeout=600)
        result["llm_stub"] = {
            "tokens": cfg.tokens,
            "delay_ms": cfg.delay_ms,
            "first_token_ms": cfg.first_token_ms,
        }
    return result


def markdown(result: Mapping[str, Any]) -> str:
    """A table: latency on the left, deterministic counts on the right."""
    head = (
        "| case | status | p50 ms | p99 ms | TTFT p50 ms | tok/s | logs | spans | redis RT "
        "| db | audit | hops | llm | +mods (1st) |"
    )
    rows = [head, "|" + " --- |" * 14]
    for name, c in result["cases"].items():
        n = c.get("counts", {})
        rows.append(
            f"| {name} | {c['status']} | {c.get('p50_ms', '-')} | {c.get('p99_ms', '-')} "
            f"| {c.get('ttft_p50_ms', '-')} | {c.get('tokens_per_s_p50', '-')} "
            f"| {n.get('log_records', '-')} | {n.get('spans', '-')} | {n.get('redis_round_trips', '-')} "
            f"| {n.get('db_calls', '-')} | {n.get('audit_events', '-')} | {n.get('thread_hops', '-')} "
            f"| {n.get('llm_calls', '-')} | {c.get('first_request', {}).get('modules_imported', '-')} |"
        )
    return "\n".join(rows)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--redis", choices=("fake", "none"), default="fake")
    parser.add_argument(
        "--no-chat", action="store_true", help="skip /v1/chat and /v1/chat/stream"
    )
    parser.add_argument(
        "--quick", action="store_true", help="a quarter of the iterations"
    )
    parser.add_argument(
        "--counts",
        action="store_true",
        help="deterministic counts only: no timing loops, a fast stub",
    )
    parser.add_argument(
        "--profile",
        metavar="CASE",
        help="profile 200 requests of one case (health, authed, chat, ...) with "
        "pyinstrument if installed, else cProfile",
    )
    parser.add_argument("--markdown", action="store_true")
    parser.add_argument("--tokens", type=int, default=StubConfig.tokens)
    parser.add_argument("--delay-ms", type=float, default=StubConfig.delay_ms)
    args = parser.parse_args(argv)
    if args.child:
        _child(args)
        return 0
    result = measure(
        redis=args.redis,
        chat=not args.no_chat,
        quick=args.quick,
        counts_only=args.counts,
        profile=args.profile,
        stub=None
        if args.counts
        else StubConfig(tokens=args.tokens, delay_ms=args.delay_ms),
    )
    if args.profile:
        print(result.pop("profile", ""))
    print(
        markdown(result)
        if args.markdown
        else json.dumps(result, indent=2, sort_keys=True)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
