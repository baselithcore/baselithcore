"""Request and response models of the plugin management API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class PluginEnableRequest(BaseModel):
    """Request to enable a plugin."""

    config: dict[str, Any] | None = Field(
        default=None,
        description="Configuration to use instead of the plugin's block in the "
        "plugin config file. `{}` is an explicit, empty configuration.",
    )


class PluginReloadRequest(BaseModel):
    """Request to reload a plugin."""

    config: dict[str, Any] | None = Field(
        default=None,
        description="Configuration to use instead of the plugin's block in the "
        "plugin config file. `{}` is an explicit, empty configuration.",
    )


class PluginActionResponse(BaseModel):
    """Response for plugin actions."""

    success: bool
    message: str
    plugin_name: str
    state: str | None = None
    restart_required: bool = Field(
        default=False,
        description="The action took effect, but part of the plugin needs a "
        "restart of the process to follow: its routes still run the code loaded "
        "before a reload, or its app middleware could not be added to (or "
        "removed from) the running app. `message` says which.",
    )


class PluginListResponse(BaseModel):
    """Response for plugin listing."""

    plugins: list[dict[str, Any]]
    total: int
    active: int
    disabled: int
    failed: int


class PluginStatusResponse(BaseModel):
    """Response for plugin status."""

    lifecycle: dict[str, Any]
    dependency_graph: dict[str, list[str]]


__all__ = [
    "PluginActionResponse",
    "PluginEnableRequest",
    "PluginListResponse",
    "PluginReloadRequest",
    "PluginStatusResponse",
]
