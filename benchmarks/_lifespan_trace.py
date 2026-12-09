"""Per-step timing of the application lifespan, found by introspection.

No step name is hard-coded: every module-level function the startup modules
bind is wrapped *in that module's namespace*, so whatever the lifespan calls
today is timed and a lane that renames or splits a step does not blind the probe.
Each step records its wall time, the modules it imported and its call depth, so
the output reads as a tree of where the cold start goes.
"""

from __future__ import annotations

import functools
import importlib
import inspect
import sys
import time
from collections.abc import Callable
from typing import Any

#: Modules whose bound functions make up the startup sequence.
STARTUP_MODULES: tuple[str, ...] = (
    "baselith.core.api.lifespan",
    "baselith.core.api._runtime_services",
    "baselith.core.api._plugin_runtime",
    "baselith.core.api._recovery_startup",
    "baselith.core.api._regulatory_startup",
    "baselith.core.api.startup_checks",
    "baselith.core.api._schema_check",
)


class StepRecorder:
    """Collects ``(label, depth, ms, modules_imported)`` in call order."""

    def __init__(self) -> None:
        self.steps: list[dict[str, Any]] = []
        self._depth = 0

    def _record(self, label: str, depth: int, started: float, mods_before: int) -> None:
        self.steps.append(
            {
                "step": label,
                "depth": depth,
                "ms": round((time.perf_counter() - started) * 1000, 2),
                "modules": len(sys.modules) - mods_before,
            }
        )

    def wrap(self, label: str, func: Callable[..., Any]) -> Callable[..., Any]:
        """Return ``func`` instrumented; coroutine functions stay coroutines."""
        recorder = self

        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def awrapper(*args: Any, **kwargs: Any) -> Any:
                depth = recorder._depth
                recorder._depth += 1
                started, mods = time.perf_counter(), len(sys.modules)
                try:
                    return await func(*args, **kwargs)
                finally:
                    recorder._depth = depth
                    recorder._record(label, depth, started, mods)

            return awrapper

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            depth = recorder._depth
            recorder._depth += 1
            started, mods = time.perf_counter(), len(sys.modules)
            try:
                return func(*args, **kwargs)
            finally:
                recorder._depth = depth
                recorder._record(label, depth, started, mods)

        return wrapper

    def instrument(self) -> list[str]:
        """Wrap the startup functions; return the labels that were wrapped."""
        wrapped: list[str] = []
        for modname in STARTUP_MODULES:
            try:
                module = importlib.import_module(modname)
            except ImportError:
                continue
            for name, obj in list(vars(module).items()):
                if not inspect.isfunction(obj) or name.startswith("__"):
                    continue
                if name in {"lifespan", "create_app"}:
                    continue
                label = f"{modname.rsplit('.', 1)[-1]}.{name}"
                setattr(module, name, self.wrap(label, obj))
                wrapped.append(label)
        wrapped.extend(self._instrument_plugin_enable())
        return wrapped

    def _instrument_plugin_enable(self) -> list[str]:
        """Time each ``enable_plugin`` call, labelled with the plugin name."""
        try:
            hotreload = importlib.import_module("baselith.core.plugins.hotreload")
        except ImportError:
            return []
        labels: list[str] = []
        recorder = self
        for cls_name, cls in list(vars(hotreload).items()):
            enable = (
                getattr(cls, "enable_plugin", None) if inspect.isclass(cls) else None
            )
            if enable is None or not inspect.iscoroutinefunction(enable):
                continue

            @functools.wraps(enable)
            async def traced(
                self_: Any, name: str, *a: Any, __f: Any = enable, **k: Any
            ) -> Any:
                depth = recorder._depth
                recorder._depth += 1
                started, mods = time.perf_counter(), len(sys.modules)
                try:
                    return await __f(self_, name, *a, **k)
                finally:
                    recorder._depth = depth
                    recorder._record(f"enable_plugin[{name}]", depth, started, mods)

            cls.enable_plugin = traced
            labels.append(f"{cls_name}.enable_plugin")
        return labels

    def report(self, *, min_ms: float = 1.0) -> list[dict[str, Any]]:
        """Steps that cost at least ``min_ms`` or imported modules, outermost last
        in call order (a step is recorded when it *finishes*)."""
        return [s for s in self.steps if s["ms"] >= min_ms or s["modules"] > 0]
