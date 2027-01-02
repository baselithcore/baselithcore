"""FastAPI endpoints for plugin hot-reload management."""

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from baselith.core.middleware.platform_guard import platform_admin
from baselith.core.utils.logsafe import sanitize_log_value

from ._api_models import (
    PluginActionResponse,
    PluginEnableRequest,
    PluginListResponse,
    PluginReloadRequest,
    PluginStatusResponse,
)
from .app_setup import plugin_restart_reason
from .hotreload import HotReloadController
from .lifecycle import PluginState
from .metrics import get_metrics_collector

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/plugins",
    tags=["Plugin Management"],
    dependencies=[Depends(platform_admin("plugin management"))],
)


# Global controller instance (will be set during app startup)
_controller: HotReloadController | None = None


def set_hot_reload_controller(controller: HotReloadController) -> None:
    """
    Set the global hot-reload controller instance.

    This should be called during application startup.
    """
    global _controller
    _controller = controller


def get_controller() -> HotReloadController:
    """Get hot-reload controller or raise error."""
    if _controller is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Plugin hot-reload system not initialized",
        )
    return _controller


def _restart_reason(
    app: Any, controller: HotReloadController, plugin_name: str
) -> str | None:
    """Why the plugin's current state needs a restart to be fully true."""
    disabled = controller.lifecycle.get_state(plugin_name) == PluginState.DISABLED
    return plugin_restart_reason(app, plugin_name, disabled=disabled)


def _action_response(
    http_request: Request, plugin_name: str, success: bool, done: str, failed: str
) -> PluginActionResponse:
    """Log and describe the outcome of an enable, disable or reload.

    Args:
        http_request: The request, for the application and the caller's address.
        plugin_name: The name the caller used.
        success: Whether the controller completed the action.
        done: The action in the past tense, e.g. ``"enabled"``.
        failed: The action as an infinitive, e.g. ``"enable"``.
    """
    controller = get_controller()
    canonical = controller.resolve_plugin_name(plugin_name)
    state = controller.lifecycle.get_state(canonical)
    reason = (
        _restart_reason(http_request.app, controller, canonical) if success else None
    )
    logger.info(
        "AUDIT | PLUGIN | %s result plugin=%r success=%s from=%s restart=%s",
        failed,
        sanitize_log_value(plugin_name),
        success,
        http_request.client.host if http_request.client else "unknown",
        reason is not None,
    )
    if not success:
        outcome = f"failed to {failed}"
    elif reason is not None:
        outcome = f"{done}; {reason}"
    else:
        outcome = f"{done} successfully"
    return PluginActionResponse(
        success=success,
        message=f"Plugin '{plugin_name}' {outcome}",
        plugin_name=plugin_name,
        state=state.value if state else None,
        restart_required=reason is not None,
    )


@router.get("/", response_model=PluginListResponse)
async def list_plugins(http_request: Request) -> PluginListResponse:
    """
    List all plugins with their current state.

    Returns:
        List of plugins with metadata and state information
    """
    controller = get_controller()
    lifecycle = controller.lifecycle

    plugins_data = []
    states = lifecycle.get_all_states()

    for plugin_name, state in states.items():
        plugin = controller.registry.get(plugin_name)
        discovery = controller.registry.get_discovered_plugin(plugin_name)
        metadata = lifecycle.get_plugin_metadata(plugin_name) or {}
        plugin_metadata = (
            plugin.metadata if plugin else (discovery.metadata if discovery else None)
        )

        plugin_info = {
            "name": plugin_name,
            "state": state.value,
            "version": plugin_metadata.version if plugin_metadata else None,
            "description": plugin_metadata.description if plugin_metadata else None,
            "author": plugin_metadata.author if plugin_metadata else None,
            "dependencies": (
                plugin_metadata.plugin_dependencies if plugin_metadata else {}
            ),
            "required_resources": (
                plugin_metadata.required_resources if plugin_metadata else []
            ),
            "metadata": metadata,
            "restart_required": _restart_reason(
                http_request.app, controller, plugin_name
            )
            is not None,
        }
        plugins_data.append(plugin_info)

    # Count by state
    active_count = sum(1 for s in states.values() if s == PluginState.ACTIVE)
    disabled_count = sum(1 for s in states.values() if s == PluginState.DISABLED)
    failed_count = sum(1 for s in states.values() if s == PluginState.FAILED)

    return PluginListResponse(
        plugins=plugins_data,
        total=len(plugins_data),
        active=active_count,
        disabled=disabled_count,
        failed=failed_count,
    )


@router.get("/{plugin_name}", response_model=dict[str, Any])
async def get_plugin_info(plugin_name: str, http_request: Request) -> dict[str, Any]:
    """
    Get detailed information about a specific plugin.

    Args:
        plugin_name: Name of the plugin

    Returns:
        Plugin details including state, metadata, and dependencies
    """
    controller = get_controller()
    lifecycle = controller.lifecycle
    # Accept the directory name as well as the manifest name.
    plugin_name = controller.resolve_plugin_name(plugin_name)

    state = lifecycle.get_state(plugin_name)
    if not state:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Plugin '{plugin_name}' not found",
        )

    plugin = controller.registry.get(plugin_name)
    discovery = controller.registry.get_discovered_plugin(plugin_name)
    metadata = lifecycle.get_plugin_metadata(plugin_name)
    plugin_metadata = (
        plugin.metadata if plugin else (discovery.metadata if discovery else None)
    )

    info: dict[str, Any] = {
        "name": plugin_name,
        "state": state.value,
        "lifecycle_metadata": metadata,
        "restart_required": _restart_reason(http_request.app, controller, plugin_name)
        is not None,
    }

    if plugin_metadata:
        info.update(
            {
                "version": plugin_metadata.version,
                "description": plugin_metadata.description,
                "author": plugin_metadata.author,
                "plugin_dependencies": plugin_metadata.plugin_dependencies,
                "python_dependencies": plugin_metadata.python_dependencies,
                "required_resources": plugin_metadata.required_resources,
                "optional_resources": plugin_metadata.optional_resources,
                "min_core_version": plugin_metadata.min_core_version,
                "max_core_version": plugin_metadata.max_core_version,
                "homepage": plugin_metadata.homepage,
                "license": plugin_metadata.license,
                "tags": plugin_metadata.tags,
            }
        )

    return info


@router.post("/{plugin_name}/enable", response_model=PluginActionResponse)
async def enable_plugin(
    plugin_name: str,
    http_request: Request,
    request: PluginEnableRequest | None = None,
) -> PluginActionResponse:
    """Enable a plugin for this process (not persisted to config).

    Without a `config` in the body the plugin gets its block in the plugin
    config file.

    Args:
        plugin_name: Name of the plugin to enable
        request: Optional configuration to use instead

    Returns:
        Action response; ``restart_required`` flags pending app middleware.
    """
    controller = get_controller()
    client = http_request.client.host if http_request.client else "unknown"
    safe_name = sanitize_log_value(plugin_name)
    logger.info("AUDIT | PLUGIN | enable plugin=%r from=%s", safe_name, client)

    success = await controller.enable_plugin(
        plugin_name, request.config if request else None
    )
    return _action_response(http_request, plugin_name, success, "enabled", "enable")


@router.post("/{plugin_name}/disable", response_model=PluginActionResponse)
async def disable_plugin(
    plugin_name: str, http_request: Request
) -> PluginActionResponse:
    """
    Disable an active plugin for this process (not persisted to config).

    Its routes answer `503` until it is enabled again, and neither a request nor
    an intent activates it.

    Args:
        plugin_name: Name of the plugin to disable

    Returns:
        Action response; ``restart_required`` flags app middleware that stays.
    """
    controller = get_controller()
    client = http_request.client.host if http_request.client else "unknown"
    safe_name = sanitize_log_value(plugin_name)
    logger.info("AUDIT | PLUGIN | disable plugin=%r from=%s", safe_name, client)

    success = await controller.disable_plugin(plugin_name)
    return _action_response(http_request, plugin_name, success, "disabled", "disable")


@router.post("/{plugin_name}/reload", response_model=PluginActionResponse)
async def reload_plugin(
    plugin_name: str,
    http_request: Request,
    request: PluginReloadRequest | None = None,
) -> PluginActionResponse:
    """
    Reload a plugin (hot-reload).

    Without a `config` in the body the plugin gets its block in the plugin
    config file.

    Args:
        plugin_name: Name of the plugin to reload
        request: Optional configuration to use instead

    Returns:
        Action response; ``restart_required`` is set when the plugin has routes,
        which run the previous code until the process restarts.
    """
    controller = get_controller()
    client = http_request.client.host if http_request.client else "unknown"
    safe_name = sanitize_log_value(plugin_name)
    logger.info("AUDIT | PLUGIN | reload plugin=%r from=%s", safe_name, client)

    success = await controller.reload_plugin(
        plugin_name, request.config if request else None
    )
    return _action_response(http_request, plugin_name, success, "reloaded", "reload")


@router.post("/reload-all", response_model=dict[str, Any])
async def reload_all_plugins(http_request: Request) -> dict[str, Any]:
    """
    Reload all active plugins, each with its block in the plugin config file.

    Returns:
        Reload status per plugin, and the plugins whose routes run the previous
        code until the process restarts
    """
    controller = get_controller()
    client = http_request.client.host if http_request.client else "unknown"
    logger.info("AUDIT | PLUGIN | reload-all from=%s", client)

    results = await controller.reload_all_plugins()

    success_count = sum(1 for success in results.values() if success)
    total_count = len(results)
    logger.info(
        "AUDIT | PLUGIN | reload-all result succeeded=%d failed=%d from=%s",
        success_count,
        total_count - success_count,
        client,
    )
    return {
        "results": results,
        "summary": {
            "total": total_count,
            "succeeded": success_count,
            "failed": total_count - success_count,
        },
        "restart_required": [
            name
            for name, success in results.items()
            if success and _restart_reason(http_request.app, controller, name)
        ],
    }


@router.get("/status/overview", response_model=PluginStatusResponse)
async def get_plugin_status() -> PluginStatusResponse:
    """
    Get overview of plugin system status.

    Returns:
        Lifecycle summary and dependency graph
    """
    controller = get_controller()

    status_data = controller.get_reload_status()

    return PluginStatusResponse(
        lifecycle=status_data["lifecycle"],
        dependency_graph=status_data["dependency_graph"],
    )


@router.get("/{plugin_name}/dependents")
async def get_plugin_dependents(plugin_name: str) -> dict[str, Any]:
    """
    Get list of plugins that depend on this plugin.

    Args:
        plugin_name: Name of the plugin

    Returns:
        List of dependent plugin names
    """
    controller = get_controller()
    plugin_name = controller.resolve_plugin_name(plugin_name)

    state = controller.lifecycle.get_state(plugin_name)
    if not state:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Plugin '{plugin_name}' not found",
        )

    dependents = controller.find_dependent_plugins(plugin_name)

    return {
        "plugin_name": plugin_name,
        "dependents": dependents,
        "count": len(dependents),
    }


# === Phase 3: Metrics & Monitoring Endpoints ===


@router.get("/metrics/{plugin_name}")
async def get_plugin_metrics(plugin_name: str) -> dict[str, Any]:
    """
    Get detailed metrics for a specific plugin.

    Args:
        plugin_name: Name of the plugin

    Returns:
        Plugin metrics including timing, errors, state history
    """
    metrics_collector = get_metrics_collector()
    plugin_metrics = metrics_collector.get_plugin_metrics(plugin_name)

    if not plugin_metrics:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No metrics found for plugin '{plugin_name}'",
        )

    return plugin_metrics


@router.get("/metrics/system/overview")
async def get_system_metrics() -> dict[str, Any]:
    """
    Get system-wide plugin metrics.

    Returns:
        Aggregated metrics across all plugins
    """
    metrics_collector = get_metrics_collector()
    return metrics_collector.get_system_metrics()


@router.get("/metrics/system/performance")
async def get_performance_metrics() -> dict[str, Any]:
    """
    Get performance summary for all plugins.

    Returns:
        Performance statistics (load times, reload times, error rates)
    """
    metrics_collector = get_metrics_collector()
    return metrics_collector.get_performance_summary()


@router.get("/metrics/all")
async def get_all_metrics() -> dict[str, Any]:
    """
    Get metrics for all tracked plugins.

    Returns:
        Dictionary mapping plugin names to their metrics
    """
    metrics_collector = get_metrics_collector()
    return metrics_collector.get_all_metrics()


@router.delete("/metrics/{plugin_name}")
async def reset_plugin_metrics(
    plugin_name: str, http_request: Request
) -> dict[str, Any]:
    """
    Reset metrics for a specific plugin.

    Args:
        plugin_name: Name of the plugin

    Returns:
        Success message
    """
    client = http_request.client.host if http_request.client else "unknown"
    safe_name = sanitize_log_value(plugin_name)
    logger.info("AUDIT | PLUGIN | reset-metrics plugin=%r from=%s", safe_name, client)
    metrics_collector = get_metrics_collector()
    metrics_collector.reset_metrics(plugin_name)

    return {
        "success": True,
        "message": f"Metrics reset for plugin '{plugin_name}'",
    }


@router.delete("/metrics/system/reset")
async def reset_all_metrics(http_request: Request) -> dict[str, Any]:
    """
    Reset all plugin metrics.

    Returns:
        Success message
    """
    client = http_request.client.host if http_request.client else "unknown"
    logger.info("AUDIT | PLUGIN | reset-all-metrics from=%s", client)
    metrics_collector = get_metrics_collector()
    metrics_collector.reset_metrics()

    return {
        "success": True,
        "message": "All plugin metrics reset",
    }
