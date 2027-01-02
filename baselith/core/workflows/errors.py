"""What a failed node or run may say about its failure.

A run's error reaches the HTTP caller, the trigger's webhook, the checkpoint and
an MCP client. This package words its own ("LLM node 'x' needs a prompt"), and a
CODE node quotes the stderr of the code the workflow carries, which is its
output. A node handler, a tool or an agent someone registered can raise anything,
an upstream's answer included, so of those only the kind is told.
"""

from __future__ import annotations

__all__ = [
    "NodeDataError",
    "NodeFailedError",
    "error_code",
    "error_text",
    "is_final",
    "leaves_graph",
]


class NodeDataError(ValueError):
    """What a node was given, or what a model answered it, is not what it needs.

    Raised from the parser's own error, with a message this package wrote: the
    workflow's author has to read which item or which field it was.
    """


class NodeFailedError(Exception):
    """A node failed; the message is what its record already says.

    Args:
        message: The failure, in this package's words.
        code: Why, as one of the codes of
            :mod:`baselith.core.orchestration.run_failure`, when it is known.
    """

    def __init__(self, message: str | None, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


def error_text(exc: BaseException) -> str:
    """The text of ``exc`` if this package wrote it, else its type and status."""
    from baselith.core.orchestration.run_failure import failure_text

    return failure_text(exc, within="baselith.core.workflows")


def error_code(exc: BaseException) -> str:
    """Why the node or the run failed, as the code an orchestrated run carries."""
    from baselith.core.orchestration.run_failure import RUN_FAILED, failure_code

    if isinstance(exc, NodeFailedError):
        return exc.code or RUN_FAILED
    return failure_code(exc)


def leaves_graph(exc: BaseException) -> bool:
    """Whether ``exc`` is about the run and not about the node that raised it.

    A pending approval, a run another executor took over and an administrator's
    stop reach whoever started the workflow as they are. A spent budget ends the
    workflow as a failed result with its ``error_code``.
    """
    from baselith.core.orchestration.run_failure import is_budget_error, steers_run

    return steers_run(exc) and not is_budget_error(exc)


def is_final(exc: BaseException) -> bool:
    """Whether another attempt at the node is ruled out, ``retries`` or not."""
    from baselith.core.orchestration.idempotency import ToolCallInFlight
    from baselith.core.orchestration.run_failure import BUDGET_EXCEEDED, steers_run

    return (
        isinstance(exc, ToolCallInFlight)  # an effect nobody may repeat
        or steers_run(exc)
        or (isinstance(exc, NodeFailedError) and exc.code == BUDGET_EXCEEDED)
    )
