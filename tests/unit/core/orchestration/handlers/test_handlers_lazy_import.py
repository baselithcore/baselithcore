"""Resolving a built-in handler must not load the swarm package.

``baselith.core.orchestration.handlers`` imported ``SwarmHandler`` at the bottom
of its ``__init__``, so the first time any handler module was resolved (the RAG
handler included) seven modules of the experimental ``swarm`` package loaded with
it. ``SwarmHandler`` now resolves on first access instead; every name keeps
importing from the package exactly as before.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

pytestmark = [pytest.mark.unit]


def _run(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
    )


class TestSwarmHandlerStillResolves:
    """Characterization: what callers could always do keeps working."""

    def test_the_package_name_is_the_class_defined_in_swarm_handler(self):
        from baselith.core.orchestration import handlers
        from baselith.core.orchestration.handlers.swarm_handler import SwarmHandler

        assert handlers.SwarmHandler is SwarmHandler
        assert SwarmHandler.__module__ == (
            "baselith.core.orchestration.handlers.swarm_handler"
        )

    def test_the_literal_all_still_lists_every_handler(self):
        from baselith.core.orchestration import handlers

        assert handlers.__all__ == [
            "BaseFlowHandler",
            "BaseStreamHandler",
            "FlowHandler",
            "MultiModalReasoningHandler",
            "ReasoningHandler",
            "StreamHandler",
            "SwarmHandler",
            "VisionHandler",
        ]

    def test_every_exported_name_imports_from_the_package(self):
        from baselith.core.orchestration import handlers

        for name in handlers.__all__:
            assert getattr(handlers, name) is not None

    def test_the_orchestrator_still_registers_the_collaborative_task_handler(self):
        result = _run(
            "from baselith.core.orchestration.orchestrator import Orchestrator;"
            "handler = Orchestrator()._flow_handlers['collaborative_task'];"
            "assert type(handler).__name__ == 'SwarmHandler', type(handler);"
            "assert type(handler).__module__.endswith('handlers.swarm_handler')"
        )
        assert result.returncode == 0, result.stderr


class TestSwarmIsLoadedOnDemand:
    def test_resolving_the_rag_handler_does_not_load_swarm(self):
        result = _run(
            "import sys, baselith.core.orchestration.handlers.rag;"
            "loaded = [m for m in sys.modules if m.startswith('baselith.core.swarm')];"
            "assert not loaded, loaded"
        )
        assert result.returncode == 0, result.stderr

    def test_importing_the_handlers_package_does_not_load_swarm(self):
        result = _run(
            "import sys, baselith.core.orchestration.handlers;"
            "assert not [m for m in sys.modules if m.startswith('baselith.core.swarm')]"
        )
        assert result.returncode == 0, result.stderr

    def test_accessing_swarm_handler_loads_it_then(self):
        result = _run(
            "import sys;"
            "from baselith.core.orchestration import handlers;"
            "assert 'baselith.core.swarm.colony' not in sys.modules;"
            "cls = handlers.SwarmHandler;"
            "assert cls.__name__ == 'SwarmHandler';"
            "assert 'baselith.core.swarm.colony' in sys.modules;"
            "assert handlers.SwarmHandler is cls;"
            "assert 'SwarmHandler' in dir(handlers)"
        )
        assert result.returncode == 0, result.stderr

    def test_the_other_handlers_stay_eager_and_unchanged(self):
        result = _run(
            "import sys;"
            "from baselith.core.orchestration import handlers;"
            "names = ('reasoning', 'vision', 'multimodal_reasoning');"
            "assert all(f'baselith.core.orchestration.handlers.{n}' in sys.modules "
            "for n in names)"
        )
        assert result.returncode == 0, result.stderr

    def test_an_unknown_name_is_still_an_attribute_error(self):
        from baselith.core.orchestration import handlers

        with pytest.raises(AttributeError):
            handlers.NoSuchHandler
