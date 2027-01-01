"""
Cost Control Middleware

Controls computational costs (LLM tokens, GraphDB queries) per request.
Provides budget tracking and enforcement.
"""

from __future__ import annotations

import contextvars
import time
from dataclasses import dataclass, field
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from baselith.core.config import get_app_config, get_storage_config
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)


@dataclass
class CostStats:
    """Cost statistics for the current request."""

    tokens_used: int = 0
    graph_queries: int = 0
    sql_queries: int = 0
    start_time: float = field(default_factory=time.time)
    queries_log: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """Convert to dictionary for logging/reporting."""
        return {
            "tokens_used": self.tokens_used,
            "graph_queries": self.graph_queries,
            "sql_queries": self.sql_queries,
            "duration": round(time.time() - self.start_time, 3),
        }


# ContextVar for per-request isolation
_cost_context: contextvars.ContextVar[CostStats | None] = contextvars.ContextVar(
    "cost_stats", default=None
)


#: ASGI scope key shared with ``baselith.core.middleware.quota``: set once a request
#: has consumed resources, so a later refundable status stays charged.
WORK_DONE_SCOPE_KEY = "baselith.work_done"


#: What a caller is told when a budget is exceeded. The exception text carries the
#: configured thresholds ("Token limit exceeded: 12000/10000"); that is operator
#: information, logged, never sent. Shared by the HTTP ``429`` and the WebSocket
#: error frame so the two surfaces answer identically.
BUDGET_EXCEEDED_DETAIL = "Request budget exceeded for this deployment."


class BudgetExceededError(Exception):
    """Raised when a budget limit is exceeded."""

    pass


def _loop_token_cap() -> int | None:
    """``ORCHESTRATOR_LOOP_MAX_TOKENS``; ``None`` when it is disabled (0)."""
    from baselith.core.config.orchestration import get_orchestration_config

    cap = get_orchestration_config().loop_max_tokens
    return cap if cap > 0 else None


class CostController:
    """
    Controller for tracking and limiting computational costs.

    Uses contextvars for thread-safe/async-safe state management.

    Tokens have one authority, the run's ``LoopBudget``: while one counts a call
    this controller only keeps the total for the cost report. A call made
    outside any run (a route that asks the model directly) is held to the same
    cap here. An explicit ``agent_max_tokens`` is a second, deprecated ceiling
    enforced in both cases.

    Example:
        ```python
        # In middleware
        cost_controller.initialize()

        # In application code
        cost_controller.track_tokens(100, model="gpt-4")
        stats = cost_controller.get_stats()
        ```
    """

    def __init__(
        self,
        enabled: bool = True,
        agent_max_tokens: int | None = None,
        graph_query_limit: int = 100,
        graph_max_hops: int = 5,
        sql_query_limit: int = 0,
    ) -> None:
        self.enabled = enabled
        self.agent_max_tokens = agent_max_tokens
        self.graph_query_limit = graph_query_limit
        self.graph_max_hops = graph_max_hops
        # 0 = unlimited: relational (Postgres) queries are counted for
        # observability but never gate a request (an agentic turn does hundreds).
        self.sql_query_limit = sql_query_limit

    def initialize(self) -> None:
        """Initialize a new counter for the current context."""
        _cost_context.set(CostStats())

    def get_stats(self) -> CostStats | None:
        """Get current statistics (if initialized)."""
        return _cost_context.get()

    def track_tokens(
        self, count: int, model: str = "unknown", *, budgeted: bool = False
    ) -> None:
        """
        Increment token counter.

        Args:
            count: Number of tokens used
            model: Model name for logging
            budgeted: A ``LoopBudget`` counts these tokens too and enforces
                the request's cap on them.

        Raises:
            BudgetExceededError: If token budget is exceeded
        """
        stats = _cost_context.get()
        if not stats or not self.enabled:
            return

        stats.tokens_used += count

        cap = self.agent_max_tokens
        if cap is None and not budgeted:
            cap = _loop_token_cap()
        if cap is not None and stats.tokens_used > cap:
            logger.error(f"🛑 BUDGET EXCEEDED: Tokens {stats.tokens_used} > {cap}")
            raise BudgetExceededError(
                f"Token limit exceeded: {stats.tokens_used}/{cap}"
            )

    def track_query(self, cypher: str) -> None:
        """
        Track a graph database query.

        Args:
            cypher: Cypher query string

        Raises:
            BudgetExceededError: If query limit is exceeded
        """
        stats = _cost_context.get()
        if not stats or not self.enabled:
            return

        stats.graph_queries += 1
        stats.queries_log.append(cypher[:100] + "..." if len(cypher) > 100 else cypher)

        if stats.graph_queries > self.graph_query_limit:
            logger.error(
                f"🛑 BUDGET EXCEEDED: Graph Queries {stats.graph_queries} > {self.graph_query_limit}"
            )
            raise BudgetExceededError(
                f"Graph query limit exceeded: {stats.graph_queries}/{self.graph_query_limit}"
            )

        # Pattern validation for unbounded queries
        stripped = cypher.strip().upper()
        if "MATCH (N) RETURN N" in stripped or "MATCH (N) DETACH DELETE N" in stripped:
            if "WHERE" not in stripped and "LIMIT" not in stripped:
                logger.warning(f"⚠️ Potentially unbounded query detected: {cypher}")

    def track_sql_query(self, sql: Any) -> None:
        """Track a relational (Postgres) query.

        Separate from :meth:`track_query` (graph/Cypher): a single agentic HTTP
        request legitimately runs hundreds of SQL statements (tool reads plus the
        final persistence write), so SQL must NOT be charged against the tight
        graph-query budget. Enforced only when ``sql_query_limit > 0``; the
        default (0) counts for observability but never raises — so a normal DB
        write (e.g. saving a chat transcript at the end of a turn) is never
        blocked by upstream read fan-out.

        Args:
            sql: SQL query — a string or a psycopg ``Composed``/``SQL`` object.
                Stringified lazily, only when a positive limit consumes the text.

        Raises:
            BudgetExceededError: only if a positive ``sql_query_limit`` is set
                and exceeded.
        """
        stats = _cost_context.get()
        if not stats or not self.enabled:
            return

        stats.sql_queries += 1

        # Only track/enforce detail when a limit is set (default 0 skips both the
        # log growth — hundreds of statements per request — and the check).
        if self.sql_query_limit > 0:
            text = sql if isinstance(sql, str) else str(sql)
            stats.queries_log.append(text[:100] + "…" if len(text) > 100 else text)
            if stats.sql_queries > self.sql_query_limit:
                logger.error(
                    f"🛑 BUDGET EXCEEDED: SQL Queries "
                    f"{stats.sql_queries} > {self.sql_query_limit}"
                )
                raise BudgetExceededError(
                    f"SQL query limit exceeded: "
                    f"{stats.sql_queries}/{self.sql_query_limit}"
                )

    def check_hops(self, hops: int) -> None:
        """
        Verify traversal depth limit.

        Args:
            hops: Number of graph hops

        Raises:
            BudgetExceededError: If hop limit is exceeded
        """
        if not self.enabled:
            return

        if hops > self.graph_max_hops:
            logger.error(f"🛑 TRAVERSAL LIMIT: Hops {hops} > {self.graph_max_hops}")
            raise BudgetExceededError(
                f"Max hop limit exceeded: {hops}/{self.graph_max_hops}"
            )


# Initialize global instance with config
_app_config = get_app_config()
_storage_config = get_storage_config()

cost_controller = CostController(
    enabled=_app_config.cost_control_enabled,
    agent_max_tokens=_app_config.agent_max_tokens,
    graph_query_limit=_storage_config.graph_query_limit,
    graph_max_hops=_storage_config.graph_max_hops,
    sql_query_limit=_storage_config.sql_query_limit,
)


def _retry_after_headers(exc: BudgetExceededError) -> dict[str, str] | None:
    """``Retry-After`` for a breach that carries a back-off hint, else ``None``."""
    retry_after = getattr(exc, "retry_after", None)
    if isinstance(retry_after, int | float) and retry_after > 0:
        return {"Retry-After": str(int(retry_after))}
    return None


class CostControlMiddleware:
    """Pure ASGI middleware that initializes per-request cost tracking.

    Avoids the overhead of ``BaseHTTPMiddleware`` (anyio task wrapping +
    duplicate queues), preserves streaming semantics, and short-circuits
    non-HTTP scopes. A long-lived connection has no per-request boundary to
    open a context at, so the chat WebSocket calls
    :meth:`CostController.initialize` itself at the start of every turn;
    without a context :meth:`CostController.track_tokens` and the other
    ``track_*`` calls are silent no-ops and no ceiling applies.
    """

    def __init__(
        self, app: ASGIApp, controller: CostController = cost_controller
    ) -> None:
        self.app = app
        self.controller = controller

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        self.controller.initialize()
        budget_error: BudgetExceededError | None = None
        response_started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except BudgetExceededError as exc:
            budget_error = exc
            logger.warning(f"Cost limit blocked request: {exc}")
        finally:
            stats = self.controller.get_stats()
            if stats is not None:
                # DEBUG keeps the cost report off the hot path in production
                # while remaining available for local diagnostics.
                logger.debug(
                    "cost_report",
                    method=scope.get("method", ""),
                    path=scope.get("path", ""),
                    tokens=stats.tokens_used,
                    db_queries=stats.graph_queries,
                    duration_seconds=round(time.time() - stats.start_time, 3),
                )

        if budget_error is not None and not response_started:
            # The handler ran up to the budget before this refusal: the outer
            # quota layer must not read the 429 as "no work was done".
            scope[WORK_DONE_SCOPE_KEY] = True
            # Lazy: baselith.core.api.errors imports BudgetExceededError from here.
            from baselith.core.api.errors import problem_response

            # The exception text carries the configured limits
            # ("Token limit exceeded: 12000/10000"); that is operator
            # information, already logged above, not something a caller
            # needs. The client gets the fact, not the thresholds — in the
            # same RFC 9457 shape (and with the request id) as every other
            # error the API emits.
            response = problem_response(
                status_code=429,
                code="budget_exceeded",
                title="Quota exceeded",
                detail=BUDGET_EXCEEDED_DETAIL,
                error_type=BudgetExceededError.__name__,
                instance=scope.get("path") or None,
                headers=_retry_after_headers(budget_error),
            )
            await response(scope, receive, send)
