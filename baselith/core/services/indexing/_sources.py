"""Reading document sources: resolve a file path, iterate a source, close it."""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)


def resolve_document_path(
    file_path: str, configured_root: Any
) -> tuple[Path, Path | None]:
    """Resolve ``file_path`` inside the documents root.

    Args:
        file_path: Absolute, or relative to the documents root.
        configured_root: The ``documents_root`` setting.

    Returns:
        The resolved path and the resolved root (``None`` when none is set).

    Raises:
        ValueError: The path, or the target of a symlink, is outside the root.
    """
    raw_path = Path(file_path).expanduser()
    allowed_root: Path | None = None
    if isinstance(configured_root, (str, Path)):
        allowed_root = (Path.cwd() / Path(configured_root).expanduser()).resolve()

    if raw_path.is_absolute() or allowed_root is None:
        path = raw_path.resolve()
    else:
        path = (allowed_root / raw_path).resolve()

    if allowed_root is not None and not path.is_relative_to(allowed_root):
        raise ValueError(
            f"Access denied: '{file_path}' is outside the allowed documents directory."
        )
    return path, allowed_root


async def iter_source_items(source: Any) -> AsyncIterator[Any]:
    """Iterate a source whose ``iter_items`` may be sync, async or awaitable."""
    items = source.iter_items()
    if inspect.isawaitable(items):
        items = await items

    if hasattr(items, "__aiter__"):
        async for item in items:
            yield item
    else:
        for item in items:
            yield item


async def close_source(name: str, source: Any) -> None:
    """Close a source if it can be closed; a failure is logged, never raised."""
    close = getattr(source, "close", None)
    if not callable(close):
        return
    try:
        if inspect.iscoroutinefunction(close):
            await close()
        else:
            close()
    except Exception as e:
        logger.warning(f"Error closing source {name}: {e}")
