"""API versioning: the ``/v1`` mount and the deprecation of unprefixed paths.

Every data/API router is served twice: under ``/v1`` (the stable, versioned
contract new clients pin to — the SDKs already do) and at its historical
unprefixed path, kept live so existing clients do not break. The unprefixed
copy is included with ``deprecated=True`` — which marks its operations
deprecated in the OpenAPI document — and with a tiny marker dependency that
flags the request scope, so
:class:`baselith.core.middleware.api_deprecation.APIDeprecationMiddleware` can announce
it on the wire with an RFC 9745 ``Deprecation`` header and a
``Link: </v1/...>; rel="successor-version"`` (RFC 5829). A dependency rather
than the matched route's ``deprecated`` attribute, because FastAPI keeps the
include-level flag on a private per-include context, not on the route.

Operational surfaces are *not* versioned or deprecated: health/readiness
probes, ``/metrics``, ``/status``, the ``/admin`` dashboard and the discovery
documents keep their single unprefixed path, because probes, Prometheus,
nginx and the Helm chart address them directly.

WebSocket routers (:func:`versioned_websocket_routers`) are served the same
two ways, but without the marker dependency: a handshake carries no
``Deprecation`` header a client reliably sees, and the dependency's
``Request`` parameter does not resolve on a WebSocket scope. The ``/v1``
path is the canonical one; the unprefixed one is deprecated in the docs only.

``API_V1_ENABLED=false`` (or ``0``/``no``/``off``) turns the ``/v1`` copies
off; the unprefixed paths are then the only ones and are not marked
deprecated. Any other value, ``on`` included, keeps them mounted.

Operation ids follow the same split (:func:`generate_operation_id`): a ``/v1``
operation gets a short, version-free id (``webhooks_create_webhook``), while the
deprecated unprefixed copy keeps the id FastAPI derives from the path, so
nothing generated from the deprecated surface changes.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any, Final

from fastapi import APIRouter, Depends, Request
from fastapi.routing import APIRoute
from fastapi.utils import generate_unique_id

#: Path prefix of the versioned API.
V1_PREFIX: Final = "/v1"

#: When the unprefixed API paths were deprecated (2026-10-04T00:00:00Z), as
#: the RFC 9745 structured-field date the ``Deprecation`` header carries.
DEPRECATION_TIMESTAMP: Final = 1791072000
DEPRECATION_HEADER_VALUE: Final = f"@{DEPRECATION_TIMESTAMP}"

#: ASGI scope key the marker dependency sets on a deprecated-path request.
DEPRECATED_SCOPE_KEY: Final = "baselith.deprecated_api_path"

_NON_ALNUM: Final = re.compile(r"[^a-z0-9]+")


def _slug(value: object) -> str:
    """Lower-case ``value`` (an ``Enum`` member by its value) to ``[a-z0-9_]``."""
    text = str(getattr(value, "value", value)).lower()
    return _NON_ALNUM.sub("_", text).strip("_")


def generate_operation_id(route: APIRoute) -> str:
    """Name an operation for the OpenAPI ``operationId`` field.

    Passed to ``FastAPI(generate_unique_id_function=...)``. FastAPI's own id
    embeds the path, the HTTP verb and the version
    (``create_webhook_v1_webhooks_post``), so every ``/v1`` operation was
    renamed by the mount itself and a client generator produced unreadable
    method names. This keeps the stable part only.

    * A ``/v1`` operation is ``{group}_{handler}``: ``group`` is the route's
      first tag, or the first path segment after ``/v1`` when it has none, and
      ``handler`` is the endpoint function's name. The group is omitted when
      the handler name already starts with it (``chat``, not ``chat_chat``).
    * Every other operation (the deprecated unprefixed copies and the
      operational surface) keeps FastAPI's id byte for byte.

    Ids are plain ``[a-z0-9_]`` strings. Two ``/v1`` handlers that share a tag
    and a function name collide, and FastAPI then warns about the duplicate id.

    Args:
        route: The route being added to the application.

    Returns:
        The ``operationId`` of the route's operation.
    """
    path = route.path_format
    if not path.startswith(f"{V1_PREFIX}/"):
        return str(generate_unique_id(route))
    group = _slug(route.tags[0]) if route.tags else ""
    group = group or _slug(path.split("/")[2])
    name = _slug(route.name)
    if not group or name == group or name.startswith(f"{group}_"):
        return name
    return f"{group}_{name}"


async def mark_deprecated_path(request: Request) -> None:
    """Dependency: flag this request as served by a deprecated unprefixed path.

    Args:
        request: The incoming request; its ASGI scope gets
            :data:`DEPRECATED_SCOPE_KEY` set, which
            :class:`~baselith.core.middleware.api_deprecation.APIDeprecationMiddleware`
            reads when the response starts.
    """
    request.scope[DEPRECATED_SCOPE_KEY] = True


def api_v1_enabled() -> bool:
    """Whether the ``/v1`` copies are mounted (``API_V1_ENABLED``, default on).

    Parsed by :func:`baselith.core.utils.env_flags.env_bool`: only an explicit
    ``0``/``false``/``no``/``off`` unmounts ``/v1``; an unrecognised value
    keeps the default and logs a warning.
    """
    # Lazy: ``baselith.core.utils`` sits on a less stable tier than this package.
    from baselith.core.utils.env_flags import env_bool

    return env_bool("API_V1_ENABLED", True)


def legacy_include_kwargs() -> dict[str, Any]:
    """``include_router`` keywords for an unprefixed copy of an API router.

    Empty when ``/v1`` is disabled: the unprefixed path is then the only one
    and is not deprecated.
    """
    if not api_v1_enabled():
        return {}
    return {"deprecated": True, "dependencies": [Depends(mark_deprecated_path)]}


def versioned_routers(routers: Iterable[APIRouter]) -> list[APIRouter]:
    """Wrap API routers as a deprecated unprefixed copy plus a ``/v1`` copy.

    Returns the routers unchanged when ``/v1`` is disabled. Each wrapper is
    its own ``APIRouter`` so the original router objects are never mutated
    (the app factory and the plugin may both hold them).

    Args:
        routers: The API routers to expose.

    Returns:
        Every unprefixed (deprecated) copy first, then every ``/v1`` copy, so
        route matching order between the routers is preserved in each group.
    """
    originals = list(routers)
    if not api_v1_enabled():
        return originals
    legacy: list[APIRouter] = []
    current: list[APIRouter] = []
    for router in originals:
        unprefixed = APIRouter()
        unprefixed.include_router(router, **legacy_include_kwargs())
        legacy.append(unprefixed)
        v1 = APIRouter(prefix=V1_PREFIX)
        v1.include_router(router)
        current.append(v1)
    return legacy + current


def versioned_websocket_routers(routers: Iterable[APIRouter]) -> list[APIRouter]:
    """Serve WebSocket routers at their unprefixed path and under ``/v1``.

    Unlike :func:`versioned_routers`, the unprefixed copy gets no deprecation
    marker (see the module docstring): the routers are mounted as they are,
    plus one ``/v1`` wrapper each. Returns the routers unchanged when ``/v1``
    is disabled.

    Args:
        routers: Routers holding WebSocket routes.

    Returns:
        The original routers, then one ``/v1``-prefixed wrapper per router.
    """
    originals = list(routers)
    if not api_v1_enabled():
        return originals
    current: list[APIRouter] = []
    for router in originals:
        v1 = APIRouter(prefix=V1_PREFIX)
        v1.include_router(router)
        current.append(v1)
    return originals + current


__all__ = [
    "DEPRECATED_SCOPE_KEY",
    "DEPRECATION_HEADER_VALUE",
    "DEPRECATION_TIMESTAMP",
    "V1_PREFIX",
    "api_v1_enabled",
    "generate_operation_id",
    "legacy_include_kwargs",
    "mark_deprecated_path",
    "versioned_routers",
    "versioned_websocket_routers",
]
