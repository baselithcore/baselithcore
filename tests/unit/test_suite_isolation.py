"""What one test leaves in the process must not reach the next one."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from baselith.core.mcp.tool_review import (
    has_tool_list_reviewers,
    register_tool_list_reviewer,
)

pytestmark = [pytest.mark.unit]


@pytest.mark.parametrize("turn", [1, 2])
def test_a_tool_list_reviewer_does_not_outlive_its_test(turn: int) -> None:
    """The second turn starts after the first one left a reviewer registered."""
    assert not has_tool_list_reviewers()
    register_tool_list_reviewer(lambda _server, tools: tools, owner=f"turn-{turn}")
    assert has_tool_list_reviewers()


def test_the_contract_suite_leaves_the_database_flag_alone() -> None:
    """Its app is built with the database off; the module that keeps the flag is not."""
    code = (
        "import tests.contracts.test_openapi_conformance\n"
        "from baselith.core.db import connection\n"
        "print('enabled', connection.POSTGRES_ENABLED)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=100,
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "POSTGRES_ENABLED": "true"},
        check=False,
    )
    assert "enabled True" in done.stdout, done.stderr[-2000:]


def test_an_app_started_by_a_test_indexes_nothing() -> None:
    """Start-up indexing would write to the vector store the machine runs.

    The developer's ``.env`` names the store, the sources and the embedding
    provider, so a lifespan test could fill a real collection and pay for the
    embeddings.
    """
    from baselith.core.services.bootstrap import create_bootstrapper

    assert create_bootstrapper().enabled is False
