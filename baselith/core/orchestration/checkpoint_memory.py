"""In-process checkpoint store.

Split out of :mod:`baselith.core.orchestration.checkpoint` so that module keeps only the
contract (``Checkpoint``/``CheckpointStore``) and the replay manager, while the
concrete in-memory backend lives beside its Postgres counterpart
(``checkpoint_postgres``). ``checkpoint`` re-exports
:class:`InMemoryCheckpointStore`, so existing imports keep working.
"""

from __future__ import annotations

import copy
import time
from typing import Any

from baselith.core.orchestration.checkpoint import (
    DEFAULT_RESUMABLE_LIMIT,
    MAX_RESUMABLE_LIMIT,
    RESUMABLE_STATUSES,
    STATUS_COMPLETED,
    STATUS_FAILED,
    Checkpoint,
)
from baselith.core.orchestration.checkpoint_erasure import subject_run_ids
from baselith.core.orchestration.checkpoint_errors import (
    CheckpointConflictError,
    CheckpointLeaseHeldError,
)

_deepcopy = copy.deepcopy


def _copy_json_shaped(value: Any) -> Any:
    """Deep-copy JSON-shaped data, delegating anything else to ``deepcopy``.

    ``copy.deepcopy`` runs on every ``save``/``load`` — i.e. once per agent
    step — and its generic machinery (memo table, ``__deepcopy__``/
    ``__reduce_ex__`` dispatch per node) costs ~4x a specialized walk over the
    plain JSON container types. A checkpoint is a JSON snapshot by contract, so
    in practice the walk covers the whole payload; **any** other value (tuple,
    set, bytes, ``datetime``, ``UUID``, non-``str`` dict key, custom object,
    dict/list subclass) is handed to ``deepcopy`` untouched, which keeps the
    result value- and type-identical to a plain ``deepcopy`` of the input.

    A JSON round-trip (``loads(dumps(x))``) is *not* a deepcopy substitute: it
    silently rewrites tuples to lists, ``datetime``/``UUID`` to strings and
    NaN/Infinity to ``null``, which would corrupt run state instead of failing
    loudly.
    """
    kind = type(value)
    if kind is dict:
        out: dict[Any, Any] = {}
        for key, item in value.items():
            if type(key) is not str:
                # Outside the JSON contract: don't reproduce key semantics
                # by hand, just deepcopy the whole mapping.
                return _deepcopy(value)
            out[key] = _copy_json_shaped(item)
        return out
    if kind is list:
        return [_copy_json_shaped(item) for item in value]
    if kind is str or kind is int or kind is float or kind is bool or value is None:
        # Immutable atoms: deepcopy returns them as-is too.
        return value
    return _deepcopy(value)


def _copy_state(data: dict[str, Any]) -> dict[str, Any]:
    """``_copy_json_shaped`` with a safety net for self-referential state.

    A cycle would recurse forever in the fast walk, while ``deepcopy``'s memo
    table handles it. Cyclic state is out of contract (it cannot be persisted
    by the Postgres backend), but the in-memory store must not become the only
    place that crashes on it.
    """
    try:
        copied: dict[str, Any] = _copy_json_shaped(data)
        return copied
    except RecursionError:
        return _deepcopy(data)


class InMemoryCheckpointStore:
    """In-process checkpoint store for tests and single-process use.

    Deep-copies on save and load so callers can't mutate stored state through a
    retained reference — matching the isolation a real datastore provides.

    With ``history_enabled`` every save also appends an immutable snapshot of
    the checkpoint at that version (state history / time-travel; see
    :mod:`baselith.core.orchestration.checkpoint_history`), trimmed to the newest
    ``history_limit`` snapshots per run (0 = unlimited).

    ``max_entries`` bounds the number of retained runs: once exceeded, the
    oldest *finished* run is evicted first; only when every retained run is
    still unfinished does the hard cap evict the oldest of them. ``None`` (the default) keeps the store unbounded for
    backward compatibility — but the default checkpoint-store factory always
    passes a bound, because with checkpointing on by default an unbounded
    per-run dict would leak for the process lifetime.
    """

    def __init__(
        self,
        history_enabled: bool = False,
        history_limit: int = 200,
        max_entries: int | None = None,
    ) -> None:
        self._store: dict[str, dict[str, Any]] = {}
        self._history_enabled = history_enabled
        self._history_limit = history_limit
        self._history: dict[str, list[dict[str, Any]]] = {}
        self._max_entries = max_entries

    @property
    def history_enabled(self) -> bool:
        """Whether every save also records an immutable per-version snapshot.

        Every store exposes ``list_snapshots``; only a store built with
        ``history_enabled=True`` ever fills it, so readers ask this instead of
        inferring history from the method's presence.
        """
        return self._history_enabled

    def _evict_over_cap(self) -> None:
        """Drop the oldest runs beyond ``max_entries`` (finished ones first)."""
        cap = self._max_entries
        if cap is None:
            return
        while len(self._store) > cap:
            victim = next(
                (
                    rid
                    for rid, data in self._store.items()
                    if data.get("status") in (STATUS_COMPLETED, STATUS_FAILED)
                ),
                None,
            )
            if victim is None:
                # Every retained run is unfinished: the hard cap still wins —
                # an in-memory store that OOMs the process loses them all.
                victim = next(iter(self._store))
            self._store.pop(victim, None)
            self._history.pop(victim, None)

    def _check_version(self, checkpoint: Checkpoint) -> dict[str, Any] | None:
        """The stored row, after the compare-and-swap check on ``version``.

        Also fenced on the lease owner: a row owned by someone else is never
        written, even at a current version (see ``checkpoint_postgres_sql``).
        """
        stored = self._store.get(checkpoint.run_id)
        if stored is not None and (
            stored.get("version", 0) != checkpoint.version
            or stored.get("owner") not in (None, checkpoint.owner)
        ):
            raise CheckpointConflictError(checkpoint.run_id, checkpoint.version)
        return stored

    def _snapshot(self, run_id: str, data: dict[str, Any]) -> None:
        if self._history_enabled:
            snapshots = self._history.setdefault(run_id, [])
            snapshots.append(_copy_state(data))
            if 0 < self._history_limit < len(snapshots):
                del snapshots[: len(snapshots) - self._history_limit]

    async def save(self, checkpoint: Checkpoint) -> None:
        """Insert, or overwrite while the stored version is still ours (CAS)."""
        self._check_version(checkpoint)
        checkpoint.updated_at = time.time()
        checkpoint.version += 1
        data = _copy_state(checkpoint.to_dict())
        self._store[checkpoint.run_id] = data
        self._evict_over_cap()
        self._snapshot(checkpoint.run_id, data)

    async def save_step(
        self,
        checkpoint: Checkpoint,
        key: str,
        entry: dict[str, Any],
        trajectory_entry: dict[str, Any],
    ) -> None:
        """Persist ONE new step without re-copying the accumulated steps.

        Same contract as the Postgres fast path: called after
        ``CheckpointManager.run_step`` mutated the in-memory checkpoint. The
        new step and trajectory line are appended and every other field
        (budget, plugin data, inputs, lease, …) is rewritten, so the stored
        state equals what a full :meth:`save` would produce. Cumulative copy
        work over an n-step run stays O(n) in steps. Falls back to a full
        :meth:`save` when the run is not stored yet.
        """
        stored = self._check_version(checkpoint)
        if stored is None:
            await self.save(checkpoint)
            return
        checkpoint.updated_at = time.time()
        checkpoint.version += 1
        stored.update(_copy_state(checkpoint.head_dict()))
        stored["steps"][key] = _copy_state(entry)
        stored["trajectory"].append(_copy_json_shaped(trajectory_entry))
        self._snapshot(checkpoint.run_id, stored)

    async def claim(
        self,
        run_id: str,
        owner: str,
        lease_seconds: float,
        *,
        now: float | None = None,
    ) -> Checkpoint | None:
        """Take the run's lease (see ``checkpoint_lease``); None when absent.

        Raises:
            CheckpointLeaseHeldError: Another owner's lease is still live.
        """
        return self._claim(run_id, owner, lease_seconds, now, counted=0)

    async def claim_resume(
        self,
        run_id: str,
        owner: str,
        lease_seconds: float,
        *,
        now: float | None = None,
    ) -> Checkpoint | None:
        """:meth:`claim` that also adds one to ``resume_attempts``."""
        return self._claim(run_id, owner, lease_seconds, now, counted=1)

    def _claim(
        self,
        run_id: str,
        owner: str,
        lease_seconds: float,
        now: float | None,
        *,
        counted: int,
    ) -> Checkpoint | None:
        stored = self._store.get(run_id)
        if stored is None:
            return None
        current = time.time() if now is None else now
        holder, expires = stored.get("owner"), stored.get("lease_expires_at")
        if holder not in (None, owner) and expires is not None and expires > current:
            raise CheckpointLeaseHeldError(run_id, holder, expires)
        if holder != owner:
            # Fencing: a write still in flight from the previous owner must
            # now lose its compare-and-swap.
            stored["version"] = stored.get("version", 0) + 1
        stored["owner"] = owner
        stored["lease_expires_at"] = current + lease_seconds
        stored["resume_attempts"] = stored.get("resume_attempts", 0) + counted
        return Checkpoint.from_dict(_copy_state(stored))

    async def renew_lease(
        self,
        run_id: str,
        owner: str,
        lease_seconds: float,
        *,
        now: float | None = None,
    ) -> bool:
        """Extend ``owner``'s lease; False when the run is no longer theirs."""
        stored = self._store.get(run_id)
        if stored is None or stored.get("owner") != owner:
            return False
        current = time.time() if now is None else now
        stored["lease_expires_at"] = current + lease_seconds
        return True

    async def release_lease(self, run_id: str, owner: str) -> None:
        """Clear the lease if ``owner`` still holds it."""
        stored = self._store.get(run_id)
        if stored is not None and stored.get("owner") == owner:
            stored["owner"] = None
            stored["lease_expires_at"] = None

    async def cancel_resume(self, run_id: str, owner: str) -> None:
        """Undo ``owner``'s :meth:`claim_resume`: the count and the lease."""
        stored = self._store.get(run_id)
        if stored is not None and stored.get("owner") == owner:
            stored["resume_attempts"] = max(stored.get("resume_attempts", 0) - 1, 0)
            await self.release_lease(run_id, owner)

    async def load(self, run_id: str) -> Checkpoint | None:
        data = self._store.get(run_id)
        return Checkpoint.from_dict(_copy_state(data)) if data is not None else None

    async def delete(self, run_id: str) -> None:
        self._store.pop(run_id, None)
        self._history.pop(run_id, None)

    async def find_subject_runs(self, subject_id: str, tenant_id: str) -> list[str]:
        """Run ids the subject started in the tenant (this process only)."""
        return subject_run_ids(self._store.values(), subject_id, tenant_id)

    async def erase_runs(self, run_ids: list[str], tenant_id: str) -> int:
        """Delete runs and their snapshots; returns the runs removed."""
        removed = 0
        for run_id in run_ids:
            stored = self._store.get(run_id)
            if stored is None or (stored.get("tenant_id") or "default") != tenant_id:
                continue
            del self._store[run_id]
            self._history.pop(run_id, None)
            removed += 1
        return removed

    async def list_snapshots(self, run_id: str) -> list[dict[str, Any]]:
        """Version-ascending summaries of the run's recorded snapshots."""
        return [
            {
                "version": d["version"],
                "status": d["status"],
                "step": d["step"],
                "updated_at": d["updated_at"],
            }
            for d in self._history.get(run_id, [])
        ]

    async def load_snapshot(self, run_id: str, version: int) -> Checkpoint | None:
        """Full checkpoint state as recorded at ``version``, or None."""
        for d in self._history.get(run_id, []):
            if d["version"] == version:
                return Checkpoint.from_dict(_copy_state(d))
        return None

    async def list_resumable(
        self, tenant_id: str | None = None, *, limit: int | None = None
    ) -> list[str]:
        """Resumable ``run_id``s, bounded like the Postgres backend.

        Args:
            tenant_id: Optional tenant scope.
            limit: Page size; ``None`` uses
                :data:`~baselith.core.orchestration.checkpoint.DEFAULT_RESUMABLE_LIMIT`.
        """
        page_size = DEFAULT_RESUMABLE_LIMIT if limit is None else limit
        page_size = max(1, min(page_size, MAX_RESUMABLE_LIMIT))
        run_ids = [
            rid
            for rid, d in self._store.items()
            if d.get("status") in RESUMABLE_STATUSES
            and (tenant_id is None or d.get("tenant_id") == tenant_id)
        ]
        return run_ids[:page_size]

    async def list_runs(
        self,
        *,
        tenant_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        before: tuple[float, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Recent run summaries, newest first (the run-explorer read path).

        ``before`` is the ``(updated_at, run_id)`` the previous page ended on.

        Unlike :meth:`list_resumable` — which answers "what must crash recovery
        pick up" — this lists runs in *any* state so an operator can inspect a
        completed or failed run after the fact.
        """
        rows = [
            summarize_run(d)
            for d in self._store.values()
            # An unset tenant belongs to the default one — the Postgres column
            # defaults to 'default', so both backends filter identically.
            if (tenant_id is None or (d.get("tenant_id") or "default") == tenant_id)
            and (status is None or d.get("status") == status)
        ]
        rows.sort(key=lambda r: (r["updated_at"], r["run_id"]), reverse=True)
        if before is not None:
            rows = [r for r in rows if (r["updated_at"], r["run_id"]) < before]
        return rows[: max(0, limit)] if limit else rows


def summarize_run(data: dict[str, Any]) -> dict[str, Any]:
    """Project a persisted checkpoint dict onto a listing summary.

    Deliberately omits the heavy fields (``trajectory``, ``steps``,
    ``plugin_data``, ``answer``): a list of runs must stay cheap to serve, and
    the detail endpoint returns the full state.
    """
    from baselith.core.orchestration.run_report import run_error_code

    trajectory = data.get("trajectory") or []
    budget = data.get("budget") or {}
    created = float(data.get("created_at", 0.0) or 0.0)
    updated = float(data.get("updated_at", 0.0) or 0.0)
    return {
        "run_id": data.get("run_id", ""),
        "tenant_id": data.get("tenant_id"),
        "query": data.get("query", ""),
        "intent": data.get("intent"),
        "status": data.get("status", ""),
        "step": int(data.get("step", 0) or 0),
        "version": int(data.get("version", 0) or 0),
        "trajectory_length": len(trajectory),
        "error": data.get("error"),
        "awaiting_approval": bool(data.get("pending_approval")),
        "error_code": run_error_code(data.get("status"), data.get("error")),
        "duration_ms": round(max(0.0, updated - created) * 1000, 1),
        "cost_usd": budget.get("cost_usd"),
        "tokens": budget.get("tokens"),
        "forked_from": data.get("forked_from"),
        "created_at": created,
        "updated_at": updated,
    }


__all__ = ["InMemoryCheckpointStore", "summarize_run"]
