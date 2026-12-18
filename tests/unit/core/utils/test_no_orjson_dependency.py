"""``baselith/core`` must not depend on ``orjson``, directly or through FastAPI.

``orjson`` is an optional package here: ``fastapi.responses.ORJSONResponse``
asserts at *request time* when it is missing, so a handler that builds one
passes every test on a machine that happens to carry ``orjson`` through another
dependency and answers 500 on a lock-built deployment. Searching the text for
``orjson`` is not enough — ``ORJSONResponse`` is spelled in capitals — so this
walks the syntax tree for the import and for the class name.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from baselith.core.a2a.guards import CodecResponse, jsonrpc_error_response

CORE = Path(__file__).resolve().parents[4] / "baselith" / "core"

#: The codec's own docstring says what it replaced.
_ALLOWED = {CORE / "utils" / "jsoncodec.py"}


def _offences(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [
                f"import {a.name}"
                for a in node.names
                if a.name.split(".")[0] == "orjson"
            ]
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] == "orjson":
                found.append(f"from {node.module} import ...")
            found += [
                f"import {a.name}" for a in node.names if a.name == "ORJSONResponse"
            ]
        elif isinstance(node, ast.Name) and node.id == "ORJSONResponse":
            found.append("ORJSONResponse")
        elif isinstance(node, ast.Attribute) and node.attr == "ORJSONResponse":
            found.append("ORJSONResponse")
    return found


def test_core_neither_imports_orjson_nor_builds_an_orjson_response() -> None:
    offenders = {
        str(path.relative_to(CORE)): hits
        for path in sorted(CORE.rglob("*.py"))
        if path not in _ALLOWED and (hits := _offences(path))
    }

    assert offenders == {}


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ({"a": 1}, b'{"a":1}'),
        ({"ratio": float("nan")}, b'{"ratio":null}'),
        ({"text": "café"}, '{"text":"café"}'.encode()),
    ],
)
def test_the_a2a_response_renders_through_the_codec(
    content: dict[str, object], expected: bytes
) -> None:
    assert CodecResponse(content=content).body == expected


def test_a_jsonrpc_error_is_a_codec_response_with_its_status_and_headers() -> None:
    response = jsonrpc_error_response(429, -32000, "slow down", {"Retry-After": "7"})

    assert isinstance(response, CodecResponse)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "7"
    assert response.body == (
        b'{"jsonrpc":"2.0","error":{"code":-32000,"message":"slow down"},"id":null}'
    )
