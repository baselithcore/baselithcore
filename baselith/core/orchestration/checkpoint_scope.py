"""Child scopes of a run's checkpoint, and the ambient checkpoint.

A run's :class:`~baselith.core.orchestration.checkpoint.CheckpointManager`
records tool steps under content-addressed keys
(:mod:`baselith.core.orchestration.call_keys`): ``(tool, args, occurrence)``.
That identity is per *run*, which is right for one agent loop and wrong for a
composite runner. A crew whose second task calls ``search({"q": "x"})`` after
the first task did the same would, on resume, see the first task's record
answer the second task's call once the first task is replayed instead of
re-run — the occurrence counter never saw the replayed call.

A :class:`CheckpointScope` fixes that by namespacing. It is a view of the root
manager whose step keys carry a path prefix
(``crew:<hash>:0/task:3/search``) and whose occurrence counter is its own, so
every unit of a composite runner — a crew task, a group-chat turn, a swarm
subtask, a ToT expansion — gets keys that depend only on *what* it is and how
many identical units came before it inside the same parent, never on what its
siblings did. Writes still go through the root manager (one checkpoint, one
lease, one version counter).

Writes are serialised. Composite runners execute units concurrently (a
parallel crew, swarm subtasks, ToT evaluations), and two concurrent saves of
the same checkpoint object would race the compare-and-swap on ``version``: the
second write would carry the version the first one just consumed and fail with
:class:`~baselith.core.orchestration.checkpoint_errors.CheckpointConflictError`.
:class:`ScopeHost` gives the manager one lock around every store write, so
units run concurrently and only their saves queue.

The **ambient** checkpoint is a ``ContextVar`` the orchestrator binds while a
flow handler runs (and composite runners re-bind to their own scope while a
unit runs), so a crew or ToT search started from inside a handler finds the
run's checkpoint without every call site threading it through.

A unit started from inside a **step** needs one thing more. The step replays
whole, so a resumed pass never re-enters it and never counts what was started
there; counted against the ambient checkpoint, the next identical unit would land
on the replayed one's records. :func:`enclosing_unit` therefore gives it a scope
of the step itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from collections.abc import Awaitable, Callable, Iterator
from contextvars import ContextVar
from typing import Any

from baselith.core.orchestration.call_keys import (
    KEY_SCHEME_VERSION,
    CallOccurrences,
    call_step_key,
    canonical_arguments,
    is_tool_step,
    split_scoped_name,
)

__all__ = [
    "CheckpointScope",
    "ScopeHost",
    "bind_checkpoint",
    "current_checkpoint",
    "durable_step",
    "enclosing_unit",
    "executing_step",
    "resolve_checkpoint",
    "save_checkpoint",
    "step_span",
]

_active: ContextVar[Any | None] = ContextVar("baselith_active_checkpoint", default=None)
#: The scope of the step being executed; ``None`` directly inside a bound unit.
_step: ContextVar[Any | None] = ContextVar("baselith_executing_step", default=None)


def current_checkpoint() -> Any | None:
    """The checkpoint (manager or scope) bound for the running unit, if any."""
    return _active.get()


@contextlib.contextmanager
def bind_checkpoint(checkpoint: Any | None) -> Iterator[Any | None]:
    """Bind ``checkpoint`` as ambient for the block; ``None`` binds nothing."""
    if checkpoint is None:
        yield None
        return
    token = _active.set(checkpoint)
    step_token = _step.set(None)  # what is bound now is the innermost unit
    try:
        yield checkpoint
    finally:
        _step.reset(step_token)
        _active.reset(token)


def step_span(
    tool_name: str, *, category: str, cursor: int, run_id: str
) -> contextlib.AbstractContextManager[Any]:
    """The span of one executed step, named without the path of its scope."""
    from baselith.core.observability import agent_spans

    scope, name = split_scoped_name(tool_name)
    return agent_spans.step_span(
        name,
        scope=scope,
        category=category,
        is_tool=is_tool_step(category),
        cursor=cursor,
        run_id=run_id,
    )


@contextlib.contextmanager
def executing_step(root: Any, key: str) -> Iterator[None]:
    """Name ``key`` as the step of ``root`` whose body runs inside the block."""
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    token = _step.set(CheckpointScope(root, f"step:{digest}"))
    try:
        yield
    finally:
        _step.reset(token)


def enclosing_unit() -> Any | None:
    """What a unit of work started here belongs to (see module docstring).

    Returns:
        A scope of the step being executed, else the ambient checkpoint, else
        ``None`` outside a durable run.
    """
    step = _step.get()
    return step if step is not None else current_checkpoint()


def resolve_checkpoint(explicit: Any | None) -> Any | None:
    """``explicit`` when given, otherwise the ambient checkpoint."""
    return explicit if explicit is not None else current_checkpoint()


def _scope_prefix(name: str, identity: Any, occurrence: int) -> str:
    digest = hashlib.sha256(canonical_arguments(identity).encode("utf-8"))
    return f"{name}:{digest.hexdigest()[:12]}:{occurrence}"


class _ScopeFactory:
    """Shared ``scope()``: one child per ``(name, identity)`` occurrence."""

    _child_scopes: CallOccurrences | None = None
    _taken_paths: set[str] | None = None

    def _scope_path(self) -> str:
        raise NotImplementedError  # pragma: no cover - abstract

    def _scope_root(self) -> Any:
        raise NotImplementedError  # pragma: no cover - abstract

    def scope(self, name: str, identity: Any = None) -> CheckpointScope:
        """A child scope for one unit of work.

        Args:
            name: Kind of unit (``"crew"``, ``"task"``, ``"turn"``, …).
            identity: JSON-able description of the unit. Two units with the
                same ``name`` and ``identity`` under the same parent get
                consecutive occurrences (``…:0``, ``…:1``) in the order they
                ask, exactly like repeated tool calls.

        Returns:
            The scope; its steps never collide with a sibling's.
        """
        if self._child_scopes is None:
            self._child_scopes = CallOccurrences()
        occurrence = self._child_scopes.next(name, identity)
        segment = _scope_prefix(name, identity, occurrence)
        parent = self._scope_path()
        path = f"{parent}/{segment}" if parent else segment
        return CheckpointScope(self._scope_root(), path)

    def adoptable_scope(self, name: str, identity: Any) -> CheckpointScope:
        """A child scope for a unit that may not describe itself the same way twice.

        :meth:`scope` finds a unit's records by its ``identity``. That is exact,
        and for a unit whose identity holds text built on the spot (a prompt with
        the time in it, or with memories recalled a moment ago) exactly wrong: on
        a resume it matches nothing, and the unit repeats the effects it already
        had. Here such a unit takes over the records nobody has claimed in this
        pass, oldest first, among the units of the same ``name``. An exact match
        always wins.

        Args:
            name: What the unit *is*; only records under the same name are ever
                taken over. Must not contain ``/`` or ``:``.
            identity: JSON-able description of this particular unit.
        """
        if self._taken_paths is None:
            self._taken_paths = set()
        taken = self._taken_paths
        scope = self.scope(name, identity)
        while scope.path in taken:  # taken over by a unit that came first
            scope = self.scope(name, identity)
        if not scope.has_recorded_steps():
            orphan = next(
                (path for path in self._recorded_units(name) if path not in taken), None
            )
            if orphan is not None:
                scope = CheckpointScope(self._scope_root(), orphan)
        taken.add(scope.path)
        return scope

    def _recorded_units(self, name: str) -> Iterator[str]:
        """Paths of the recorded child units called ``name``, oldest first."""
        parent = self._scope_path()
        prefix = f"{parent}/{name}:" if parent else f"{name}:"
        for entry in self._scope_root().checkpoint.trajectory:
            tool = str(entry.get("tool", ""))
            if tool.startswith(prefix):
                yield prefix + tool[len(prefix) :].split("/", 1)[0]


class ScopeHost(_ScopeFactory):
    """The root-manager half: child scopes plus serialised store writes."""

    store: Any
    checkpoint: Any
    _write_lock: asyncio.Lock | None = None
    #: The user's message being saved: in memory already, not yet promised.
    _saving_message: str | None = None

    def _scope_path(self) -> str:
        return ""

    def _scope_root(self) -> Any:
        return self

    async def _persist(
        self,
        step: tuple[str, dict[str, Any], dict[str, Any]] | None = None,
    ) -> None:
        """Write the checkpoint (or just one new step) under the write lock.

        Stores may expose an incremental ``save_step`` that writes only the
        new step instead of re-serialising the whole accumulated state (which
        made an n-step run O(n²) bytes over the wire). Optional by design: a
        store implementing just the ``CheckpointStore`` protocol still works.
        """
        async with self._writes():
            await self._write(step)

    def _writes(self) -> asyncio.Lock:
        """The lock every write of this run's checkpoint is made under."""
        if self._write_lock is None:
            self._write_lock = asyncio.Lock()
        return self._write_lock

    async def _write(
        self,
        step: tuple[str, dict[str, Any], dict[str, Any]] | None = None,
    ) -> None:
        """One store write; the caller holds :meth:`_writes`."""
        # The store fences writes on the owner the *document* names, so the
        # writer's own identity goes on the copy first: a manager that lost
        # its lease and reloaded the run would otherwise carry the new
        # owner's name and pass the fence.
        owner = getattr(self, "owner", None)
        if owner is not None:
            self.checkpoint.owner = owner
        save_step = getattr(self.store, "save_step", None)
        if step is not None and save_step is not None:
            key, entry, trajectory_entry = step
            await save_step(self.checkpoint, key, entry, trajectory_entry)
        else:
            await self.store.save(self.checkpoint)

    async def add_user_message(self, entry: dict[str, Any]) -> None:
        """Store a user's message on the executing run; loops see it once saved.

        Raises:
            RunFinishedError: The run is completed or failed.
            RunInboxFullError: The run holds as many messages as it takes.
            CheckpointConflictError: The run is executed elsewhere now.
        """
        from baselith.core.orchestration.run_inbox import append_entry, drop_entry

        async with self._writes():
            if not append_entry(self.checkpoint, entry):
                return
            self._saving_message = entry["id"]
            try:
                await self._write()
            except BaseException:
                drop_entry(self.checkpoint, entry)
                raise
            finally:
                self._saving_message = None

    async def restore_pause(self) -> None:
        """Persist ``awaiting_approval`` again if later steps marked the run running.

        A unit of a concurrent fan-out that paused for approval leaves the
        others to finish their in-flight step, and each recorded step sets the
        status back to ``running``. Called once they settled, so the run that
        has a pending approval is also the run that is listed as awaiting it.
        """
        from baselith.core.orchestration.checkpoint import (
            STATUS_AWAITING_APPROVAL,
            STATUS_RUNNING,
        )

        state = self.checkpoint
        if state.pending_approval is not None and state.status == STATUS_RUNNING:
            state.status = STATUS_AWAITING_APPROVAL
            await self._persist()


class CheckpointScope(_ScopeFactory):
    """A namespaced view of a run's checkpoint manager (see module docstring).

    Duck-compatible with the manager wherever a handler or an agent takes a
    ``checkpoint``: ``run_step``, ``next_occurrence``, ``approval_decision``,
    ``await_approval``, ``ensure_lease``, ``run_id``, ``checkpoint``.

    Args:
        root: The run's :class:`CheckpointManager`.
        path: The scope's key prefix.
    """

    def __init__(self, root: Any, path: str) -> None:
        self.root = root
        self.path = path
        self._occurrences = CallOccurrences()

    def _scope_path(self) -> str:
        return self.path

    def _scope_root(self) -> Any:
        return self.root

    @property
    def run_id(self) -> str:
        """The run's id — approvals and resume address the run, not the scope."""
        return str(self.root.run_id)

    @property
    def ledger_run_id(self) -> str:
        """Run id for idempotency-ledger keys of calls made inside this scope.

        The ledger keys calls by ``(run_id, tool, args, occurrence)``; with
        per-scope occurrences, two scopes sharing the run id would share keys.
        """
        return f"{self.root.run_id}/{self.path}"

    @property
    def checkpoint(self) -> Any:
        return self.root.checkpoint

    @property
    def store(self) -> Any:
        return self.root.store

    @property
    def resumed(self) -> bool:
        return bool(self.root.resumed)

    def has_recorded_steps(self, tool_name: str | None = None) -> bool:
        """Whether the run's checkpoint already holds a step recorded under this scope.

        A resumed pass asks this *before* deciding whether a unit of work is new,
        because recording a step is itself a change to what a later pass finds.
        Steps of child scopes count: they live under this scope's path.

        Args:
            tool_name: Only a step recorded by this scope under this name (a
                step of a child scope never matches). ``None`` takes any step
                under the scope.

        Returns:
            ``True`` when such a step is recorded.
        """
        prefix = f"{KEY_SCHEME_VERSION}:{self.path}/"
        if tool_name is not None:
            prefix += f"{tool_name}:"
        return any(key.startswith(prefix) for key in self.root.checkpoint.steps)

    def is_recorded(self, tool_name: str, args: Any) -> bool:
        """See :meth:`CheckpointManager.is_recorded`, inside this scope."""
        occurrence = self._occurrences.peek(tool_name, args)
        key = call_step_key(f"{self.path}/{tool_name}", args, occurrence)
        return key in self.root.checkpoint.steps

    def next_occurrence(self, tool_name: str, args: Any) -> int:
        """Occurrence of the next ``(tool_name, args)`` step in this scope."""
        return self._occurrences.next(tool_name, args)

    async def run_step(
        self,
        tool_name: str,
        args: Any,
        fn: Callable[[], Awaitable[Any]],
        *,
        category: str = "tool",
        occurrence: int | None = None,
        persisted_args: Any | None = None,
    ) -> Any:
        """Execute or replay one step under this scope's prefix.

        ``persisted_args`` is what the step stores as its arguments when that
        is not what keys it (see ``CheckpointManager.run_step``).
        """
        if occurrence is None:
            occurrence = self._occurrences.next(tool_name, args)
        stored = {} if persisted_args is None else {"persisted_args": persisted_args}
        return await self.root.run_step(
            f"{self.path}/{tool_name}",
            args,
            fn,
            category=category,
            occurrence=occurrence,
            **stored,
        )

    def approval_decision(
        self, tool_name: str, category: str, args_digest: str | None = None
    ) -> bool | None:
        """Decision for this visit; this scope's path keeps items distinct."""
        return self.root.approval_decision(  # type: ignore[no-any-return]
            tool_name, category, args_digest, scope=self.path
        )

    async def await_approval(
        self,
        tool_name: str,
        category: str,
        args_digest: str | None = None,
        *,
        preview: str | None = None,
    ) -> None:
        await self.root.await_approval(
            tool_name, category, args_digest, scope=self.path, preview=preview
        )

    async def ensure_lease(self) -> None:
        await self.root.ensure_lease()

    async def restore_pause(self) -> None:
        await self.root.restore_pause()


async def save_checkpoint(manager: Any) -> None:
    """Write a manager's whole state, queued behind its other writes.

    For code outside the manager. Calling ``manager.store.save`` directly races
    whatever else the run is writing (a parallel unit's step, a message its user
    just sent) for the same version, and the loser fails as a conflict.
    """
    manager = getattr(manager, "root", None) or manager
    persist = getattr(manager, "_persist", None)
    if persist is not None:
        await persist()
    else:
        await manager.store.save(manager.checkpoint)


async def durable_step(
    checkpoint: Any | None,
    name: str,
    args: Any,
    fn: Callable[[], Awaitable[Any]],
    *,
    category: str = "step",
) -> Any:
    """Run ``fn`` as a checkpoint step when ``checkpoint`` is set, else directly.

    The convenience for code that is durable only when a run has a
    checkpoint: the result must be JSON-serialisable (it is persisted).

    Args:
        checkpoint: A manager, a scope, or ``None``.
        name: Step name (the ``tool_name`` of the key).
        args: Deterministic identity of the step.
        fn: Zero-arg coroutine factory doing the work.
        category: Trajectory category.

    Returns:
        ``fn()``'s result, freshly computed or replayed.
    """
    if checkpoint is None:
        return await fn()
    return await checkpoint.run_step(name, args, fn, category=category)
