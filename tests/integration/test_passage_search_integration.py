"""Integration test: hierarchical chunks on real Qdrant and pgvector.

Opt-in like the suites of the two providers: ``BASELITH_TEST_REAL_QDRANT=1`` for
the one, ``BASELITH_TEST_REAL_DB=1`` for the other.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration.passage_contract import DIM, check_passages, passage_service

from .test_hybrid_search_integration import store as store

pytestmark = [pytest.mark.integration]


async def test_a_match_brings_back_its_passage(store: tuple[Any, str]) -> None:
    provider, name = store
    await provider.create_collection(name, DIM)
    await check_passages(passage_service(provider, name))
