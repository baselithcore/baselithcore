"""``backup_graph.py`` and ``restore_graph_backup.py`` against a stand-in graph.

The production URL carries a password and may carry a database number; both
scripts split it on ``:`` and crashed. The restore also added to whatever the
graph held, pasted text into the query, and reported success after failures.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
URL = "redis://:s3cret@falkordb:6379/3"


class _Graph:
    """Answers the scripts' queries and records them."""

    def __init__(self, *, existing: int = 0, fail_on: str = "") -> None:
        self.existing = existing
        self.fail_on = fail_on
        self.queries: list[tuple[str, Any]] = []

    def query(self, cypher: str, params: Any = None) -> SimpleNamespace:
        self.queries.append((cypher, params))
        if self.fail_on and self.fail_on in cypher:
            raise RuntimeError("graph said no")
        if "count(n)" in cypher:
            rows: list[Any] = [[self.existing]]
        elif "labels(n)" in cypher:
            rows = [[0, ["Doc"], {"name": "it's"}]]
        elif "type(r)" in cypher:
            rows = [[0, 0, "SELF", {}]]
        else:
            rows = [[41]]
        return SimpleNamespace(result_set=rows)


def _load(
    name: str, graph: _Graph, monkeypatch: pytest.MonkeyPatch
) -> tuple[ModuleType, list[str]]:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    urls: list[str] = []

    def _from_url(url: str, **_kwargs: Any) -> SimpleNamespace:
        urls.append(url)
        return SimpleNamespace(ping=lambda: True)

    monkeypatch.setattr(module, "GRAPH_DB_URL", URL)
    monkeypatch.setattr(
        module, "redis", SimpleNamespace(Redis=SimpleNamespace(from_url=_from_url))
    )
    monkeypatch.setattr(module, "Graph", lambda _client, _name: graph)
    return module, urls


@pytest.fixture
def backup_file(tmp_path: Path) -> Path:
    path = tmp_path / "graph.json"
    path.write_text(
        json.dumps(
            {
                "timestamp": "t",
                "graph_name": "g",
                "nodes": [{"id": 7, "labels": ["Doc"], "properties": {"name": "it's"}}],
                "relationships": [
                    {"source_id": 7, "target_id": 7, "type": "SELF", "properties": {}}
                ],
            }
        )
    )
    return path


def test_backup_uses_the_whole_url_and_does_not_print_the_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, urls = _load("backup_graph", _Graph(), monkeypatch)

    assert module.backup_graph(tmp_path / "out.json") is True

    assert urls == [URL]
    assert "s3cret" not in capsys.readouterr().out
    assert len(json.loads((tmp_path / "out.json").read_text())["nodes"]) == 1


def test_a_backup_that_fails_while_writing_leaves_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, _ = _load("backup_graph", _Graph(), monkeypatch)

    def _half(_data: Any, handle: Any, **_kwargs: Any) -> None:
        handle.write('{"nodes": [')
        raise OSError("disk full")

    monkeypatch.setattr(module, "json", SimpleNamespace(dump=_half))

    with pytest.raises(OSError, match="disk full"):
        module.backup_graph(tmp_path / "out.json")
    assert list(tmp_path.iterdir()) == []


def test_restore_passes_values_as_parameters(
    backup_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    graph = _Graph()
    module, urls = _load("restore_graph_backup", graph, monkeypatch)

    assert module.restore_graph(backup_file) is True

    assert urls == [URL]
    assert "s3cret" not in capsys.readouterr().out
    _count, node, relationship = graph.queries
    assert "it's" not in node[0] and node[1]["props"] == {"`name`": "it's"}
    assert relationship[1]["source"] == relationship[1]["target"] == 41


def test_restore_refuses_a_graph_that_holds_nodes(
    backup_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = _Graph(existing=3)
    module, _ = _load("restore_graph_backup", graph, monkeypatch)

    assert module.restore_graph(backup_file) is False
    assert not any("CREATE" in cypher for cypher, _ in graph.queries)


def test_restore_reports_the_first_failure(
    backup_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, _ = _load("restore_graph_backup", _Graph(fail_on="CREATE"), monkeypatch)

    assert module.restore_graph(backup_file) is False
