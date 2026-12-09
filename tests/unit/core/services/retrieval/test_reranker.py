"""
Unit tests for Reranker service.
"""

from unittest.mock import MagicMock, patch

import pytest

from baselith.core.models.domain import Document, SearchResult
from baselith.core.services.retrieval.reranker import Reranker, get_reranker


@pytest.fixture
def mock_cross_encoder():
    """The shared model accessor the reranker builds its model through.

    ``CrossEncoder`` is patched too: it is what tells the reranker the
    ``[rag]`` extra is installed. The model itself comes from
    ``baselith.core.nlp.models.get_reranker`` (the process-wide instance), so
    that is the mock a test scripts.
    """
    with (
        patch("baselith.core.services.retrieval.reranker.CrossEncoder"),
        patch("baselith.core.nlp.models.get_reranker") as accessor,
    ):
        yield accessor


def test_reranker_initialization(mock_cross_encoder):
    """Test reranker initialization."""
    r = Reranker()
    assert r._model is None
    assert r._enabled is True


def test_reranker_initialization_disabled():
    """Test reranker initialization when CrossEncoder is missing."""
    with patch("baselith.core.services.retrieval.reranker.CrossEncoder", None):
        r = Reranker()
        assert r._enabled is False


def test_reranker_lazy_loading(mock_cross_encoder):
    """Test lazy loading of CrossEncoder model."""
    r = Reranker()
    mock_inst = MagicMock()
    mock_cross_encoder.return_value = mock_inst

    # First access
    model = r.model
    assert model == mock_inst
    mock_cross_encoder.assert_called_once_with(r.model_name)

    # Second access
    model2 = r.model
    assert model2 == mock_inst
    mock_cross_encoder.assert_called_once()


def test_reranker_loading_error(mock_cross_encoder):
    """Test handling of error during model loading."""
    r = Reranker()
    mock_cross_encoder.side_effect = Exception("Load fail")

    model = r.model
    assert model is None
    assert r._enabled is False


@pytest.mark.asyncio
async def test_rerank_basic(mock_cross_encoder):
    """Test basic reranking logic."""
    r = Reranker()
    mock_inst = MagicMock()
    mock_inst.predict.return_value = [0.1, 0.9]
    mock_cross_encoder.return_value = mock_inst

    results = [
        SearchResult(document=Document(id="0", content="c0"), score=0.5),
        SearchResult(document=Document(id="1", content="c1"), score=0.5),
    ]

    reranked = await r.rerank("q", results, top_k=2)
    assert len(reranked) == 2
    assert reranked[0].document.id == "1"
    assert reranked[0].score == 0.9
    assert reranked[1].document.id == "0"


@pytest.mark.asyncio
async def test_rerank_disabled_or_no_results(mock_cross_encoder):
    """Test rerank returns original when disabled or no results."""
    r = Reranker()
    r._enabled = False

    results = [SearchResult(document=Document(id="0", content="c0"), score=0.5)]
    assert await r.rerank("q", results) == results

    r._enabled = True
    assert await r.rerank("q", []) == []


@pytest.mark.asyncio
async def test_rerank_no_content(mock_cross_encoder):
    """Test rerank with documents having no content."""
    r = Reranker()
    mock_inst = MagicMock()
    mock_cross_encoder.return_value = mock_inst

    results = [SearchResult(document=Document(id="0", content=""), score=0.5)]
    assert await r.rerank("q", results) == results
    mock_inst.predict.assert_not_called()


@pytest.mark.asyncio
async def test_rerank_exception_fallback(mock_cross_encoder):
    """Test fallback to original results on exception."""
    r = Reranker()
    mock_inst = MagicMock()
    mock_inst.predict.side_effect = Exception("Runtime fail")
    mock_cross_encoder.return_value = mock_inst

    results = [SearchResult(document=Document(id="0", content="c0"), score=0.5)]
    assert await r.rerank("q", results) == results


def test_get_reranker_global():
    """Test global instance retrieval."""
    with patch("baselith.core.services.retrieval.reranker._reranker", None):
        inst = get_reranker()
        assert isinstance(inst, Reranker)
        inst2 = get_reranker()
        assert inst is inst2


@pytest.mark.asyncio
async def test_rerank_loads_model_off_the_event_loop(mock_cross_encoder):
    """The first rerank builds the CrossEncoder in a worker thread, once."""
    import asyncio
    import threading
    import time

    loop_thread = threading.get_ident()
    load_threads: list[int] = []

    def slow_load(_name):
        load_threads.append(threading.get_ident())
        time.sleep(0.05)
        inst = MagicMock()
        inst.predict.return_value = [0.5]
        return inst

    mock_cross_encoder.side_effect = slow_load
    r = Reranker()

    def results():
        return [SearchResult(document=Document(id="0", content="c0"), score=0.1)]

    await asyncio.gather(*(r.rerank("q", results()) for _ in range(5)))

    assert len(load_threads) == 1
    assert load_threads[0] != loop_thread


@pytest.mark.asyncio
async def test_two_rerankers_share_one_model_instance(mock_cross_encoder):
    """No private copy of the weights: the model is the process-wide one."""
    shared = MagicMock()
    shared.predict.return_value = [0.5]
    mock_cross_encoder.return_value = shared

    first, second = Reranker(), Reranker()

    assert await first.aload_model() is shared
    assert await second.aload_model() is shared
    mock_cross_encoder.assert_called_with(first.model_name)


@pytest.mark.asyncio
async def test_scoring_runs_on_the_bounded_inference_pool_with_the_callers_context(
    mock_cross_encoder,
):
    """Inference goes through ``run_inference``: bounded pool, tenant carried over."""
    import contextvars
    import threading

    marker: contextvars.ContextVar[str] = contextvars.ContextVar("marker", default="")
    seen: dict[str, object] = {}

    def fake_score_pairs(model, pairs):
        seen["marker"] = marker.get()
        seen["thread"] = threading.current_thread().name
        return [0.2, 0.8]

    model = MagicMock()
    mock_cross_encoder.return_value = model
    results = [
        SearchResult(document=Document(id="0", content="c0"), score=0.5),
        SearchResult(document=Document(id="1", content="c1"), score=0.5),
    ]
    marker.set("tenant-a")

    with patch(
        "baselith.core.services.retrieval.reranker.score_pairs", fake_score_pairs
    ):
        reranked = await Reranker().rerank("q", results, top_k=2)

    assert [r.document.id for r in reranked] == ["1", "0"]
    assert (
        seen["marker"] == "tenant-a"
    )  # asyncio.to_thread copies it; a bare executor would not
    assert "inference" in str(seen["thread"]).lower()
