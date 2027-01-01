"""Example Plugin Memory Integration.

Demonstrates how to interact with the core AgentMemory system.
"""

import json
from typing import Any

from baselith.core.memory.mixins.search import SHARED_SCOPE
from baselith.core.memory.types import MemoryType
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)


class ExampleMemory:
    """Memory manager for the example plugin."""

    def __init__(self, agent_memory=None):
        """Initialize memory."""
        self._memory = agent_memory
        self._initialized = False

    async def initialize(self) -> None:
        """Initialize memory system."""
        if self._initialized:
            return

        try:
            if self._memory is None:
                from baselith.core.memory import get_memory

                self._memory = get_memory()

            self._initialized = True
            logger.info("Example memory initialized")
        except Exception as e:
            logger.warning(f"Failed to initialize example memory: {e}")

    async def store_item_memory(self, item_id: str, data: dict[str, Any]) -> None:
        """Store item in long-term memory.

        Args:
            item_id: Unique identifier for the item
            data: Data to store
        """
        if not self._memory:
            return

        try:
            content = json.dumps(data)
            await self._memory.add_memory(
                content=content,
                memory_type=MemoryType.LONG_TERM,
                metadata={
                    "type": "example_item",
                    "item_id": item_id,
                },
            )
        except Exception as e:
            logger.warning(f"Failed to store item memory: {e}")

    async def recall_items(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        """Recall items from memory based on similarity.

        Args:
            query: Search query
            limit: Max results

        Returns:
            List of recalled item data
        """
        if not self._memory:
            return []

        try:
            # Items are stored without an owner, so they are knowledge every
            # user of the tenant shares. Memories of one user carry a
            # ``memory_scope`` and are read with ``RecallScope(key=...)``.
            results = await self._memory.recall(
                query=query,
                memory_type=MemoryType.LONG_TERM,
                limit=limit,
                scope=SHARED_SCOPE,
            )

            items = []
            for res in results:
                if res.metadata.get("type") != "example_item":
                    continue
                if isinstance(res.content, str):
                    try:
                        items.append(json.loads(res.content))
                    except json.JSONDecodeError:
                        continue
                elif isinstance(res.content, dict):
                    items.append(res.content)

            return items

        except Exception as e:
            logger.warning(f"Error recalling items: {e}")
            return []
