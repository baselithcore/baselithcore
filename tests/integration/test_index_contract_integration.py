"""Integration test: what a run leaves in the index, on real Qdrant and pgvector.

Opt-in like the suites of the two providers: ``BASELITH_TEST_REAL_QDRANT=1`` for
the one, ``BASELITH_TEST_REAL_DB=1`` for the other.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.integration.index_contract import CHECKS, Deployment

from .test_hybrid_search_integration import store as store

pytestmark = [pytest.mark.integration]


@pytest.mark.parametrize("check", CHECKS, ids=lambda check: check.__name__)
async def test_index_contract(
    store: tuple[Any, str], tmp_path: Path, check: Any
) -> None:
    provider, name = store
    await check(Deployment(provider, name, tmp_path / "documents"))
