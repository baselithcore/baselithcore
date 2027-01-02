"""Books what a hosted embedding API charges for.

A backend knows how many tokens the server billed, batch by batch, but it may
run on the blocking bridge's own event loop, where the quota store and the
usage sinks of the application cannot be used. So it only reports
(:func:`report_usage`), and the caller that started the work books the sum once
(:class:`MeteredEmbedding`).

An embedder on the operator's own hardware costs no dollars and is not booked.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.config.inference import EmbeddingConfig
    from baselith.core.services.llm.usage import Usage

logger = get_logger(__name__)

__all__ = [
    "MeteredEmbedding",
    "billed_model",
    "collect_usage",
    "report_usage",
    "usage_is_collected",
]

_collected: ContextVar[list[Usage] | None] = ContextVar(
    "baselith_embedding_usage", default=None
)


def billed_model(config: EmbeddingConfig) -> str | None:
    """The model *config* pays for, or ``None`` when embedding is free.

    Only an OpenAI-compatible API on a public host is taken for a paid one:
    TEI, a server on this machine or network and the in-process model are the
    operator's own.

    Args:
        config: The embedding configuration.
    """
    if config.backend != "remote" or config.api != "openai" or not config.url:
        return None
    from baselith.core.compliance.egress import internal_host

    return None if internal_host(urlsplit(config.url).hostname) else config.model


@contextmanager
def collect_usage() -> Iterator[list[Usage]]:
    """Gather the usage of every batch embedded inside the block.

    The list is shared with the threads and tasks the block starts.
    """
    used: list[Usage] = []
    token = _collected.set(used)
    try:
        yield used
    finally:
        _collected.reset(token)


def usage_is_collected() -> bool:
    """Whether a caller further up books this work."""
    return _collected.get() is not None


async def report_usage(body: object, model: str, inputs: list[str]) -> None:
    """Hand one batch's usage to the caller that books it, when there is one.

    Args:
        body: The decoded response.
        model: The requested model.
        inputs: The texts sent, to size a batch the server did not meter.
    """
    used = _collected.get()
    if used is None:
        return
    from baselith.core.services.llm.cost_control import estimate_tokens_async
    from baselith.core.services.llm.providers._openai_request import extract_usage
    from baselith.core.services.llm.usage import Usage

    usage, _ = extract_usage(body)
    if usage.is_empty:
        usage = Usage.estimate(
            await estimate_tokens_async("\n".join(inputs), model),
            0,
            response_model=usage.response_model,
        )
    used.append(usage)


class MeteredEmbedding:
    """One embedding request on a paid API: its check, calls and booking.

    Going over the run's budget is raised by :meth:`settle`, once the vectors
    are safe: they are paid for, and other callers may be waiting for them.
    """

    def __init__(self, model: str) -> None:
        """Args:
        model: The pricing id of the embedding model.
        """
        self.model = model
        #: What this request has used so far; ``None`` before any call.
        self.usage: Usage | None = None
        self._overrun: Exception | None = None

    async def check(self) -> None:
        """Refuse the request when the tenant has no budget left.

        Raises:
            CostBudgetExceededError: The tenant's spend reached its limit.
            UnknownModelCostRejected: The model has no price and the deployment
                refuses such calls.
        """
        from baselith.core.quotas.cost_enforcement import enforce_tenant_cost_budget

        await enforce_tenant_cost_budget(model=self.model)

    async def run[T](self, work: Callable[[], Awaitable[T]]) -> T:
        """Do *work* and book what it used, also when it fails half way."""
        with collect_usage() as used:
            try:
                return await work()
            finally:
                await self._book(used)

    def run_blocking[T](self, work: Callable[[], T]) -> T:
        """:meth:`run` for a caller with no event loop.

        The tenant's ledger lives on the application's loop and is not
        reachable from here: the run's budget and the usage sinks are.
        """
        from baselith.core.services.llm.usage_sinks import (
            UsageReport,
            emit_usage_report,
        )

        with collect_usage() as used:
            try:
                return work()
            finally:
                usage = self._add(used)
                if usage is not None:
                    emit_usage_report(UsageReport(model=self.model, usage=usage))
                    self._charge(usage)

    def settle(self) -> None:
        """Raise when this request put the run over one of its budgets.

        Raises:
            BudgetExceededError: It did.
        """
        if self._overrun is not None:
            raise self._overrun

    def _add(self, used: list[Usage]) -> Usage | None:
        if not used:
            return None
        usage = used[0]
        for batch in used[1:]:
            usage = usage.merge(batch)
        # Tells the ledgers which rate an embedder without a price gets.
        usage = replace(usage, embedding=True)
        self.usage = usage if self.usage is None else self.usage.merge(usage)
        return usage

    async def _book(self, used: list[Usage]) -> None:
        usage = self._add(used)
        if usage is None:
            return
        from baselith.core.services.llm._accounting import record_usage_cost
        from baselith.core.services.llm.usage_sinks import finish_ledger_write

        await finish_ledger_write(record_usage_cost(self.model, usage))
        self._charge(usage)

    def _charge(self, usage: Usage) -> None:
        from baselith.core.middleware.cost_control import (
            BudgetExceededError as RequestBudgetExceededError,
        )
        from baselith.core.orchestration.limits import BudgetExceededError
        from baselith.core.services.llm.side_calls import charge_side_usage

        try:
            charge_side_usage(self.model, usage)
        except (BudgetExceededError, RequestBudgetExceededError) as exc:
            self._overrun = exc
            logger.warning(
                "embedding_exhausted_run_budget", extra={"model": self.model}
            )
