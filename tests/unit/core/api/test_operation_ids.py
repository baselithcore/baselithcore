"""OpenAPI ``operationId`` values: readable and version-free under ``/v1``.

FastAPI derives an operation id from the handler name, the full path and the
HTTP verb, so every ``/v1`` operation carried the version in its id and a client
generated from the spec got method names such as
``create_webhook_v1_webhooks_post``. ``generate_operation_id`` keeps
``{tag}_{handler}`` for the ``/v1`` operations and leaves every other id (the
deprecated unprefixed copies, the operational surface) exactly as FastAPI makes
it, so nothing generated from the deprecated paths changes.
"""

from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys
import warnings
from collections import Counter
from enum import Enum
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from fastapi.utils import generate_unique_id

from baselith.core.api.versioning import generate_operation_id, versioned_routers

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[4]
_HTTP_METHODS = ("get", "post", "put", "patch", "delete")


class _Area(Enum):
    BILLING = "Billing Admin"


def _route(
    path: str,
    name: str = "handler",
    tags: list[str | Enum] | None = None,
    method: str = "GET",
) -> APIRoute:
    async def endpoint() -> None:  # pragma: no cover - never called
        return None

    return APIRoute(path, endpoint, methods=[method], name=name, tags=tags)


class TestGenerateOperationId:
    def test_a_v1_operation_is_its_tag_and_handler(self) -> None:
        route = _route("/v1/webhooks", "create_webhook", ["webhooks"], "POST")

        assert generate_operation_id(route) == "webhooks_create_webhook"

    def test_the_id_carries_no_path_parameter_and_no_verb(self) -> None:
        route = _route("/v1/runs/{run_id}/fork", "fork", ["runs"], "POST")

        assert generate_operation_id(route) == "runs_fork"

    def test_an_untagged_route_is_grouped_by_its_first_path_segment(self) -> None:
        route = _route("/v1/agent/status/{task_id}", "async_run_status")

        assert generate_operation_id(route) == "agent_async_run_status"

    def test_the_first_tag_wins(self) -> None:
        route = _route("/v1/x", "act", ["admin", "tenants"])

        assert generate_operation_id(route) == "admin_act"

    def test_an_enum_tag_is_read_by_value_and_slugged(self) -> None:
        route = _route("/v1/billing", "list_invoices", [_Area.BILLING])

        assert generate_operation_id(route) == "billing_admin_list_invoices"

    def test_a_handler_named_after_its_group_is_not_repeated(self) -> None:
        assert generate_operation_id(_route("/v1/chat", "chat", ["chat"])) == "chat"
        stream = _route("/v1/chat/stream", "chat_stream", ["chat"])
        assert generate_operation_id(stream) == "chat_stream"

    def test_a_tag_that_slugs_to_nothing_falls_back_to_the_path(self) -> None:
        route = _route("/v1/things/{id}", "get_thing", ["!!!"])

        assert generate_operation_id(route) == "things_get_thing"

    @pytest.mark.parametrize(
        "path", ["/webhooks", "/chat/stream", "/health", "/v1", "/v10/things"]
    )
    def test_every_other_path_keeps_the_fastapi_id_byte_for_byte(
        self, path: str
    ) -> None:
        route = _route(path, "handler", ["tag"], "POST")

        assert generate_operation_id(route) == generate_unique_id(route)

    def test_the_deprecated_copy_and_the_v1_copy_get_different_ids(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("API_V1_ENABLED", raising=False)
        router = APIRouter(prefix="/things", tags=["things"])

        @router.get("/{thing_id}")
        async def get_thing(thing_id: str) -> dict[str, str]:
            return {"id": thing_id}

        app = FastAPI(generate_unique_id_function=generate_operation_id)
        for wrapped in versioned_routers([router]):
            app.include_router(wrapped)
        with warnings.catch_warnings():
            warnings.simplefilter("error")  # a duplicate id is a warning
            schema = app.openapi()

        ids = {p: i["get"]["operationId"] for p, i in schema["paths"].items()}
        assert ids == {
            "/things/{thing_id}": "get_thing_things__thing_id__get",
            "/v1/things/{thing_id}": "things_get_thing",
        }


_CHILD = r"""
import importlib.util, json, os, sys, warnings

root = sys.argv[1]
sys.path.insert(0, root)
spec = importlib.util.spec_from_file_location(
    "export_openapi", os.path.join(root, "scripts", "export_openapi.py")
)
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)
for gate in exporter.ROUTE_GATES:
    os.environ.setdefault(gate, "true")

from fastapi.utils import generate_unique_id
import baselith.core.api.factory as factory


def build():
    app = factory.create_app()
    exporter._include_lifespan_routers(app)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        schema = app.openapi()
    ids = {
        p + "|" + m: op["operationId"]
        for p, item in schema["paths"].items()
        for m, op in item.items()
        if m in ("get", "post", "put", "patch", "delete")
    }
    return ids, [str(w.message) for w in caught]


schema_ids, warned = build()
# The same application with FastAPI's own id function: the baseline the
# unprefixed operations must still match.
factory.generate_operation_id = generate_unique_id
default_ids, _ = build()
print("===BEGIN===")
print(json.dumps(
    {"schema_ids": schema_ids, "default_ids": default_ids, "warnings": warned}
))
print("===END===")
"""


@pytest.fixture(scope="module")
def real_app() -> dict[str, Any]:
    """Build the real application, lifespan routers included, in a fresh process."""
    out = subprocess.run(
        [sys.executable, "-c", _CHILD, str(_REPO_ROOT)],
        capture_output=True,
        text=True,
        cwd=_REPO_ROOT,
        check=True,
    ).stdout
    payload: dict[str, Any] = json.loads(
        out.split("===BEGIN===")[1].split("===END===")[0]
    )
    return payload


class TestRealApplication:
    def test_no_operation_id_is_duplicated(self, real_app: dict[str, Any]) -> None:
        ids = list(real_app["schema_ids"].values())

        assert [i for i, n in Counter(ids).items() if n > 1] == []
        assert not [w for w in real_app["warnings"] if "Duplicate" in w]

    def test_v1_ids_are_short_lower_snake_and_version_free(
        self, real_app: dict[str, Any]
    ) -> None:
        v1 = {k: v for k, v in real_app["schema_ids"].items() if k.startswith("/v1/")}
        assert len(v1) > 50, "the /v1 surface was not mounted"

        for key, op_id in v1.items():
            method = key.split("|")[1]
            assert re.fullmatch(r"[a-z][a-z0-9_]*", op_id), (key, op_id)
            assert "v1" not in op_id.split("_"), (key, op_id)
            assert not op_id.endswith(f"_{method}"), (key, op_id)

    def test_known_v1_ids(self, real_app: dict[str, Any]) -> None:
        ids = real_app["schema_ids"]

        assert ids["/v1/webhooks|post"] == "webhooks_create_webhook"
        assert ids["/v1/approvals/{run_id}/decision|post"] == "approvals_decide"
        assert ids["/v1/chat|post"] == "chat"
        assert ids["/v1/health|get"] == "status_health_check"

    def test_every_other_operation_keeps_the_fastapi_id(
        self, real_app: dict[str, Any]
    ) -> None:
        ids, default_ids = real_app["schema_ids"], real_app["default_ids"]
        assert ids.keys() == default_ids.keys()

        others = [k for k in ids if not k.startswith("/v1/")]
        assert len(others) > 50
        assert [k for k in others if ids[k] != default_ids[k]] == []

    def test_the_deprecated_copies_are_frozen(self, real_app: dict[str, Any]) -> None:
        """Literal ids a generated client may already depend on."""
        ids = real_app["schema_ids"]

        assert ids["/webhooks|post"] == "create_webhook_webhooks_post"
        assert ids["/chat|post"] == "chat_chat_post"
        assert ids["/chat/stream|post"] == "chat_stream_chat_stream_post"
        assert ids["/health|get"] == "health_check_health_get"
        assert ids["/approvals/{run_id}/decision|post"] == (
            "decide_approvals__run_id__decision_post"
        )

    def test_the_committed_specs_carry_the_same_ids(
        self, real_app: dict[str, Any]
    ) -> None:
        """Each operation both the app and the committed specs have agrees."""
        app_ids = real_app["schema_ids"]
        sdk_spec = _REPO_ROOT / "sdk" / "openapi.json"
        docs_spec = (
            _REPO_ROOT / "mkdocs-site" / "docs" / "api" / "specs" / "openapi.json"
        )
        assert sdk_spec.read_bytes() == docs_spec.read_bytes()

        spec = json.loads(sdk_spec.read_text(encoding="utf-8"))
        stale = [
            (f"{p}|{m}", op["operationId"], app_ids[f"{p}|{m}"])
            for p, item in spec["paths"].items()
            for m, op in item.items()
            if m in _HTTP_METHODS
            and f"{p}|{m}" in app_ids
            and op["operationId"] != app_ids[f"{p}|{m}"]
        ]
        assert stale == [], "regenerate sdk/openapi.json and the docs copy"
