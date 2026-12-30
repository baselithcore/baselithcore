"""``CHAT_RERANKER_MODEL`` left unset follows the configured rerank server.

The reranker factories go remote only when the requested model equals
``BASELITH_RERANK_MODEL``. With the chat field at its MiniLM default and a
server serving ``bge-reranker-v2-m3``, they skipped the server and loaded
MiniLM in-process whenever sentence-transformers was installed.
"""

from __future__ import annotations

import pytest

from baselith.core.config import inference
from baselith.core.config.chat import ChatConfig
from baselith.core.nlp import _remote

_MINILM = "cross-encoder/ms-marco-MiniLM-L-6-v2"
_SERVED = "BAAI/bge-reranker-v2-m3"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch):
    for name in (
        "CHAT_RERANKER_MODEL",
        "BASELITH_RERANK_URL",
        "BASELITH_RERANK_BACKEND",
        "BASELITH_RERANK_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    saved = inference._rerank
    inference._rerank = None
    yield
    inference._rerank = saved


def _server(monkeypatch: pytest.MonkeyPatch, *, backend: str = "remote") -> None:
    monkeypatch.setenv("BASELITH_RERANK_URL", "http://rerank:8082")
    monkeypatch.setenv("BASELITH_RERANK_BACKEND", backend)
    monkeypatch.setenv("BASELITH_RERANK_MODEL", _SERVED)
    inference._rerank = None


def test_without_a_server_the_default_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ChatConfig().reranker_model == _MINILM


def test_unset_with_a_server_uses_the_served_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server(monkeypatch)
    monkeypatch.setattr(_remote, "local_runtime_installed", lambda: True)

    model = ChatConfig().reranker_model

    assert model == _SERVED
    # ... so the factory takes the remote path even with a local runtime.
    assert _remote.use_remote_reranker(model) is True


def test_an_explicit_env_value_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    _server(monkeypatch)
    monkeypatch.setenv("CHAT_RERANKER_MODEL", _MINILM)

    assert ChatConfig().reranker_model == _MINILM


def test_an_explicit_code_value_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    _server(monkeypatch)

    assert ChatConfig(reranker_model="my/reranker").reranker_model == "my/reranker"


def test_a_local_backend_is_not_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    _server(monkeypatch, backend="local")

    assert ChatConfig().reranker_model == _MINILM
