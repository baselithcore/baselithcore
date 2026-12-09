"""An in-process stand-in for the ``redis`` client that counts what it is asked.

No socket is opened. ``redis.asyncio`` and the synchronous client both have the
same three seams patched - ``execute_command``, the pipeline's ``execute`` and
its queueing ``execute_command`` - so every command the application issues is
(a) answered from a dict and (b) counted with the first project frame that
issued it. A *round trip* is one ``execute_command`` outside a pipeline, or one
pipeline ``execute``: that is the unit that costs a network hop in production.

Lua scripts are answered by recognising their text; a script the stub does not
model is answered permissively and recorded in :data:`UNKNOWN_SCRIPTS`, which the
driver reports so a count is never silently built on a guess.
"""

from __future__ import annotations

import hashlib
import re
import sys
from collections import Counter
from typing import Any

_HEX = re.compile(r"[0-9a-f]{12,}")  # hashed key tails would split one caller in many

STORE: dict[str, Any] = {}
SCRIPTS: dict[str, str] = {}
UNKNOWN_SCRIPTS: set[str] = set()

round_trips = 0
commands = 0
sync_round_trips = 0
callers: Counter[str] = Counter()
recording = True


def reset_store() -> None:
    """Forget every key (counters are left alone)."""
    STORE.clear()


def snapshot() -> dict[str, int]:
    """The counters as plain numbers."""
    return {
        "redis_round_trips": round_trips,
        "redis_commands": commands,
        "redis_sync_round_trips": sync_round_trips,
    }


def _s(value: object) -> str:
    return value.decode() if isinstance(value, (bytes, bytearray)) else str(value)


def _caller() -> str:
    frame = sys._getframe(3)
    while frame is not None:
        name = frame.f_code.co_filename
        if "/baselith/" in name and "/benchmarks/" not in name:
            return f"{name.rsplit('/baselith/', 1)[1]}:{frame.f_lineno}"
        frame = frame.f_back
    return "?"


def _script(sha: str, numkeys: int, rest: tuple[Any, ...]) -> Any:
    text = SCRIPTS.get(sha, "")
    keys = [_s(k) for k in rest[:numkeys]]
    args = rest[numkeys:]
    if "local previous = redis.call('GET', KEYS[2])" in text:  # sliding-window limiter
        current = int(STORE.get(keys[0], 0)) + 1
        STORE[keys[0]] = current
        return [current, int(STORE.get(keys[1], 0) or 0)]
    if "local out = {1}" in text:  # quota check-and-increment
        out: list[int] = [1]
        for i, key in enumerate(keys):
            STORE[key] = int(STORE.get(key, 0)) + int(args[3 * i])
            out.append(int(STORE[key]))
        return out
    if (
        "local stored = redis.call('GET', KEYS[1])" in text
    ):  # idempotency replay-or-lock
        stored = STORE.get(keys[0])
        if stored is not None:
            return [1, stored]
        if keys[1] in STORE:
            return [3]
        STORE[keys[1]] = b"1"
        return [2]
    if "DECRBY" in text:  # quota refund
        return [0 for _ in keys]
    UNKNOWN_SCRIPTS.add(text.strip()[:120] or sha)
    return None


def _run(args: tuple[Any, ...]) -> Any:
    cmd = _s(args[0]).upper()
    key = _s(args[1]) if len(args) > 1 else ""
    if cmd == "GET":
        return STORE.get(key)
    if cmd in ("SET", "SETEX", "PSETEX"):
        nx = cmd == "SET" and any(_s(a).upper() == "NX" for a in args[3:])
        if nx and key in STORE:
            return None
        STORE[key] = args[2] if cmd == "SET" else args[-1]
        return True
    if cmd == "EXISTS":
        return int(key in STORE)
    if cmd in ("INCR", "INCRBY"):
        STORE[key] = int(STORE.get(key, 0)) + (int(args[2]) if cmd == "INCRBY" else 1)
        return STORE[key]
    if cmd in ("DECR", "DECRBY"):
        STORE[key] = int(STORE.get(key, 0)) - (int(args[2]) if cmd == "DECRBY" else 1)
        return STORE[key]
    if cmd in ("DEL", "UNLINK"):
        return int(STORE.pop(key, None) is not None)
    if cmd in ("EXPIRE", "PEXPIRE", "EXPIREAT"):
        return 1
    if cmd in ("TTL", "PTTL"):
        return 60
    if cmd == "EVALSHA":
        return _script(_s(args[1]), int(args[2]), args[3:])
    if cmd == "EVAL":
        body = args[1] if isinstance(args[1], bytes) else _s(args[1]).encode()
        # Redis names a script by the SHA-1 of its body (what EVALSHA takes); the
        # fake reproduces that naming, it signs nothing.
        # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
        sha = hashlib.sha1(body, usedforsecurity=False).hexdigest()
        SCRIPTS.setdefault(sha, _s(args[1]))
        return _script(sha, int(args[2]), args[3:])
    if cmd == "MGET":
        return [STORE.get(_s(k)) for k in args[1:]]
    if cmd in ("PING", "SCRIPT"):
        return True
    return None


def _note(cmd: str, key: str, *, trips: int, count: int, sync: bool) -> None:
    global round_trips, commands, sync_round_trips
    round_trips += trips
    commands += count
    if sync:
        sync_round_trips += trips
    callers[f"{cmd} {_HEX.sub('*', key)}@{_caller()}"] += 1


async def _execute_command(self: Any, *args: Any, **options: Any) -> Any:
    if recording:
        _note(
            _s(args[0]).upper(),
            _s(args[1])[:48] if len(args) > 1 else "",
            trips=1,
            count=1,
            sync=False,
        )
    return _run(args)


async def _pipe_execute(self: Any, raise_on_error: bool = True) -> list[Any]:
    stack, self.command_stack = self.command_stack, []
    if recording:
        names = "+".join(_s(c[0][0]).upper() for c in stack)
        _note(f"PIPELINE[{names}]", "", trips=1, count=len(stack), sync=False)
    return [_run(c[0]) for c in stack]


def _sync_execute_command(self: Any, *args: Any, **options: Any) -> Any:
    if recording:
        _note(
            _s(args[0]).upper(),
            _s(args[1])[:48] if len(args) > 1 else "",
            trips=1,
            count=1,
            sync=True,
        )
    return _run(args)


def _sync_pipe_execute(self: Any, raise_on_error: bool = True) -> list[Any]:
    stack, self.command_stack = self.command_stack, []
    if recording:
        names = "+".join(_s(c[0][0]).upper() for c in stack)
        _note(f"PIPELINE[{names}]", "", trips=1, count=len(stack), sync=True)
    return [_run(c[0]) for c in stack]


def _queue(self: Any, *args: Any, **kwargs: Any) -> Any:
    self.command_stack.append((args, kwargs))
    return self


def install() -> None:
    """Patch the redis clients. Idempotent; call before the app is built."""
    import redis.asyncio.client as aio
    import redis.client as sync
    from redis.commands import core

    aio.Redis.execute_command = _execute_command  # type: ignore[method-assign,assignment]
    aio.Pipeline.execute = _pipe_execute  # type: ignore[method-assign,assignment]
    aio.Pipeline.execute_command = _queue  # type: ignore[method-assign,assignment]
    sync.Redis.execute_command = _sync_execute_command  # type: ignore[method-assign,assignment]
    sync.Pipeline.execute = _sync_pipe_execute  # type: ignore[method-assign,assignment]
    sync.Pipeline.execute_command = _queue  # type: ignore[method-assign,assignment]

    original = core.AsyncScript.__init__

    def script_init(self: Any, registered_client: Any, script: Any) -> None:
        original(self, registered_client, script)
        SCRIPTS[self.sha] = script if isinstance(script, str) else script.decode()

    core.AsyncScript.__init__ = script_init  # type: ignore[method-assign]
    sync_original = core.Script.__init__

    def sync_script_init(self: Any, registered_client: Any, script: Any) -> None:
        sync_original(self, registered_client, script)
        SCRIPTS[self.sha] = script if isinstance(script, str) else script.decode()

    core.Script.__init__ = sync_script_init  # type: ignore[method-assign]
