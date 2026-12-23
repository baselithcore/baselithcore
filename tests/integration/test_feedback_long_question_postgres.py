"""Integration test: feedback on the longest accepted question can be stored.

Runs only with the real-database opt-in::

    docker compose up -d postgres
    BASELITH_TEST_REAL_DB=1 python -m pytest tests/integration/test_feedback_long_question_postgres.py

Two btree indexes held the question whole, and a btree entry cannot exceed 2,704
bytes: only a server refuses the row, so only a server can show it no longer does.
"""

from __future__ import annotations

import uuid

import pytest

from tests.integration.test_migration_upgrade import (
    _alembic,
    _conninfo,
    real_db,
    scratch_db,
)

__all__ = ["real_db", "scratch_db"]  # fixtures

pytestmark = [pytest.mark.integration]


def test_a_question_of_the_longest_accepted_length_can_be_stored(
    scratch_db: str,
) -> None:
    """A btree on the question refused any row whose text passed 2,704 bytes."""
    import psycopg

    from baselith.core.models.chat import FeedbackRequest

    limit = next(
        m.max_length
        for m in FeedbackRequest.model_fields["query"].metadata
        if hasattr(m, "max_length")
    )
    # Random text: Postgres compresses a repetitive value under the limit.
    question = "".join(uuid.uuid4().hex for _ in range(limit // 32))
    insert = (
        "INSERT INTO chat_feedback (query, answer, feedback, timestamp) "
        "VALUES (%s, 'a', 'positive', now())"
    )

    _alembic(scratch_db, ("upgrade", "020_user_memories"))
    with (
        psycopg.connect(_conninfo(scratch_db), autocommit=True) as conn,
        pytest.raises(psycopg.errors.ProgramLimitExceeded),
    ):
        conn.execute(insert, (question,))

    _alembic(scratch_db, ("upgrade", "head"))
    with psycopg.connect(_conninfo(scratch_db), autocommit=True) as conn:
        conn.execute(insert, (question,))
        row = conn.execute("SELECT max(length(query)) FROM chat_feedback").fetchone()
    assert row == (len(question),)

    # The stored row must not block the way down to the release before.
    _alembic(scratch_db, ("downgrade", "020_user_memories"), ("upgrade", "head"))
