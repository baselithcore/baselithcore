"""A registry with no active plugin still offers what its plugins declare.

``PluginRegistry`` counts active plugins as its length, so with
``PLUGIN_AUTO_LOAD=false`` it is falsy until the first activation, and a check by
truth value dropped every handler and intent the manifests had declared.
"""

from __future__ import annotations

from typing import Any

from baselith.core.orchestration.intent_classifier import IntentClassifier
from baselith.core.orchestration.orchestrator import Orchestrator


class _Registry:
    """What the orchestrator reads, on a registry with nothing active yet."""

    def __len__(self) -> int:
        return 0

    def get_all_flow_handlers(self) -> dict[str, Any]:
        class Handler:
            async def handle(self, query: str, context: dict[str, Any]) -> Any:
                return {"response": f"shipped {query}"}

        return {"track_parcel": Handler()}

    def get_all_intent_patterns(self) -> dict[str, dict[str, Any]]:
        return {"track_parcel": {"patterns": ["parcel"], "priority": 10}}


async def test_a_discovered_plugin_serves_its_intent() -> None:
    registry: Any = _Registry()
    orchestrator = Orchestrator(plugin_registry=registry)
    result = await orchestrator.process("12", intent="track_parcel")
    assert result["response"] == "shipped 12"


async def test_a_discovered_plugin_is_classified() -> None:
    registry: Any = _Registry()
    classifier = IntentClassifier(plugin_registry=registry, llm_enabled=False)
    assert await classifier.classify("where is my parcel?") == "track_parcel"
