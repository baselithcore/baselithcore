"""``baselith vectorstore``: reading and adding a collection's keyword index."""

from __future__ import annotations

import json
from typing import Any

import pytest

from baselith.core.cli.commands import vectorstore as command
from baselith.core.config.vectorstore import get_vectorstore_config
from baselith.core.services.vectorstore.providers.qdrant_provider import QdrantProvider

pytestmark = [pytest.mark.unit]


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> QdrantProvider:
    store = QdrantProvider(mode="embedded")

    async def keep_open() -> None: ...

    monkeypatch.setattr(store.client, "close", keep_open)
    monkeypatch.setattr(
        "baselith.core.services.vectorstore._provider_factory.build_provider",
        lambda _config: store,
    )
    return store


@pytest.fixture
def naps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    taken: list[float] = []

    async def sleep(seconds: float) -> None:
        taken.append(seconds)

    monkeypatch.setattr(command.asyncio, "sleep", sleep)
    return taken


async def _fill(store: QdrantProvider, name: str = "docs") -> None:
    await store.create_collection(name, 2, lexical=False)
    await store.upsert(
        name,
        [{"id": n, "vector": [1.0, n], "payload": {"text": "word"}} for n in (1, 2, 3)],
    )


def _json(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    report: dict[str, Any] = json.loads(capsys.readouterr().out)
    return report


def test_enable_then_status(
    provider: QdrantProvider, naps: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    command.asyncio.run(_fill(provider))
    options = {"collection": "docs"}
    assert command.run_vectorstore("status", options, json_output=True) == 0
    before = _json(capsys)
    assert (before["keyword_index"], before["points"], before["indexed"]) == (
        False,
        3,
        0,
    )
    assert command.run_vectorstore("enable-hybrid", options, json_output=True) == 0
    after = _json(capsys)
    assert (after["keyword_index"], after["indexed"]) == (True, 3)
    assert naps == [30.0]  # running workers get to notice before chunks are indexed
    assert command.run_vectorstore("enable-hybrid", options) == 0
    assert "3/3" in capsys.readouterr().out
    assert naps == [30.0]


def test_no_wait(provider: QdrantProvider, naps: list[float]) -> None:
    command.asyncio.run(_fill(provider))
    options = {"collection": "docs", "no_wait": True}
    assert command.run_vectorstore("enable-hybrid", options) == 0
    assert naps == []


def test_the_configured_collection_is_the_default(
    provider: QdrantProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    name = get_vectorstore_config().collection_name
    command.asyncio.run(_fill(provider, name))
    assert command.run_vectorstore("status", {}, json_output=True) == 0
    assert _json(capsys)["collection"] == name


def test_a_missing_collection_is_an_error(
    provider: QdrantProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    options = {"collection": "nowhere"}
    assert command.run_vectorstore("enable-hybrid", options, json_output=True) == 1
    assert "nowhere" in _json(capsys)["message"]
    assert command.run_vectorstore("status", options) == 1


def test_an_unknown_command_is_refused() -> None:
    assert command.run_vectorstore("drop", {}) == 1
