"""One request with a budget, and everything its model calls were booked on."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

import baselith.core.quotas.cost_enforcement as cost_enforcement
from baselith.core.observability.span_sink import (
    SpanRecord,
    register_span_sink,
    unregister_span_sink,
)
from baselith.core.orchestration.budget_context import (
    activate_budget,
    deactivate_budget,
)
from baselith.core.orchestration.limits import LoopBudget, LoopLimits
from baselith.core.services.llm import (
    register_token_sink,
    register_usage_sink,
    unregister_token_sink,
    unregister_usage_sink,
)
from baselith.core.services.llm.usage_sinks import UsageReport


@dataclass
class Books:
    """What was checked and booked while the request ran."""

    budget: LoopBudget
    reports: list[UsageReport] = field(default_factory=list)
    tokens: list[tuple[int, str]] = field(default_factory=list)
    #: Models the tenant's budget was checked for, in order.
    checked: list[str | None] = field(default_factory=list)
    #: Dollars written to the tenant's ledger, one entry per call.
    ledger: list[float] = field(default_factory=list)
    spans: list[SpanRecord] = field(default_factory=list)
    #: Raised by the tenant check, to refuse the next call.
    refusal: Exception | None = None

    def span(self, name: str) -> dict[str, Any]:
        """The attributes of the only span called *name*."""
        (span,) = [s for s in self.spans if s.name == name]
        return span.attributes


@asynccontextmanager
async def booked_request(budget_usd: float = 100.0) -> AsyncIterator[Books]:
    """Run the block as one request; yields its books."""
    books = Books(LoopBudget(limits=LoopLimits(budget_usd=budget_usd)))

    async def check(*, model: str | None = None, **_: object) -> None:
        books.checked.append(model)
        if books.refusal is not None:
            raise books.refusal

    async def record(usd: float, **_: object) -> None:
        books.ledger.append(usd)

    def count(tokens: int, model: str) -> None:
        books.tokens.append((tokens, model))

    register_usage_sink(books.reports.append)
    register_token_sink(count)
    register_span_sink(books.spans.append)
    token = activate_budget(books.budget)
    try:
        with (
            patch.object(cost_enforcement, "enforce_tenant_cost_budget", check),
            patch.object(cost_enforcement, "record_tenant_llm_cost", record),
        ):
            yield books
    finally:
        deactivate_budget(token)
        unregister_span_sink(books.spans.append)
        unregister_token_sink(count)
        unregister_usage_sink(books.reports.append)
