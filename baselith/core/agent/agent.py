"""Typed developer-facing Agent API.

The one-import entry point for building agents on BaselithCore, in the style
popularized by typed-agent frameworks: declare the model, an optional Pydantic
``output_type``, plain-Python tools, and call :meth:`Agent.run`.

    from pydantic import BaseModel
    from baselith.core.agent import Agent

    class CityInfo(BaseModel):
        city: str
        population: int

    async def lookup_population(city: str) -> str:
        \"\"\"Look up a city's population.\"\"\"
        ...

    agent = Agent(output_type=CityInfo, tools=[lookup_population])
    result = await agent.run("Tell me about Rome")
    result.output  # -> CityInfo, validated (with automatic retry on failure)

Everything runs on the existing runtime: ``LLMService`` (provider abstraction,
caching, cost accounting, fallback chain, routing), the structured
tool-calling path, and the ambient ``LoopBudget`` — an ``Agent.run`` inside an
orchestrated request charges that request's budget like any other LLM call.

The loop keeps a **real message history** (see
:mod:`baselith.core.services.llm.messages`): the assistant turn is appended verbatim,
every tool result of a turn goes back in one user message as a
``tool_result`` block correlated by ``tool_use_id`` and flagged with
``is_error`` on failure, and the history is only ever appended to. It used to
stringify tool output into a regenerated user prompt, which lost the
correlation, lost the failure flag, lost any thinking block the model needed
replayed — and changed the prompt prefix on every iteration, so nothing could
be served from the provider's prompt cache. A service that predates the
message API still works: the history is flattened into a prompt for it.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel

from baselith.core.agent._reveal import note_reveal
from baselith.core.agent._safety import DEFAULT, collect_tools, resolve_loop_limits
from baselith.core.agent._tool_dispatch import (
    build_tool_specs,
)
from baselith.core.agent._tool_ledger import resolve_ledger
from baselith.core.agent.events import AgentEvent, Completed, Failed
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.idempotency import ToolLedger
from baselith.core.reasoning.react import ToolDefinition
from baselith.core.services.llm.message_transport import generate_over_messages
from baselith.core.services.llm.messages import (
    Message,
)
from baselith.core.services.llm.tool_calling import (
    LLMResult,
    LLMToolSpec,
    ResponseFormat,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.orchestration.checkpoint import CheckpointManager
    from baselith.core.orchestration.limits import LoopLimits

logger = get_logger(__name__)


# The lookbehind starts a run of blanks once, not again at each of its characters.
_FENCE_RE = re.compile(r"^```(?:json)?\s*|(?<!\s)\s+```$|```$", re.MULTILINE)

#: Default per-tool-call deadline. Generous enough for a slow HTTP tool, short
#: enough that a hung one fails the turn instead of the process.
DEFAULT_TOOL_TIMEOUT_SECONDS: float = 120.0


class AgentOutputValidationError(RuntimeError):
    """The model never produced output matching ``output_type``."""

    def __init__(self, message: str, last_error: Exception | None = None) -> None:
        super().__init__(message)
        self.last_error = last_error


@dataclass(frozen=True)
class AgentResult[OutputT]:
    """Outcome of one :meth:`Agent.run` call.

    Attributes:
        output: The validated ``output_type`` instance, or the plain response
            text when no ``output_type`` was declared.
        text: The final raw assistant text.
        tool_calls_made: Names of tools executed, in call order.
        iterations: LLM round-trips performed (tool loops + validation
            retries).
        messages: The conversation the loop actually sent, oldest first —
            user turns, assistant turns verbatim, and the ``tool_result``
            blocks that answered them. Useful for tracing, replay and
            evaluation; empty only for a run that never reached the model.
        history_shortened: Times what was sent had to be shortened to fit the model.
        user_text_cut: Whether that left out part of what the user wrote earlier.
    """

    output: OutputT
    text: str
    tool_calls_made: list[str] = field(default_factory=list)
    iterations: int = 0
    messages: list[Message] = field(default_factory=list)
    history_shortened: int = 0
    user_text_cut: bool = False


class Agent[OutputT]:
    """A typed agent: model + system prompt + tools + validated output.

    Args:
        model: Optional model override (deployment default when None).
        output_type: Optional Pydantic model the final answer must satisfy.
            Requested natively via the provider's structured-output API and
            validated locally; validation failures are fed back to the model
            and retried up to ``max_retries`` times.
        system_prompt: Optional system prompt.
        tools: Plain callables (sync or async — the JSON schema is inferred
            from type hints and the docstring) or explicit ``ToolDefinition``s.
        max_retries: Validation-failure retries for ``output_type``.
        max_iterations: Hard cap on LLM round-trips (tool loop + retries).
        max_identical_calls: Opt-in brake on a looping model: the first N calls
            of one tool with identical arguments run, the next is refused with
            an observation telling the model to answer, and a further one ends
            the run with ``RepeatedToolCallError``. ``None`` (default) is off.
        task_category: Optional cost-aware routing hint (TaskCategory value).
        llm_service: Injected service (tests); defaults to the shared
            context-aware :func:`baselith.core.services.llm.get_llm_service`.
        autonomy_policy: Optional
            :class:`~baselith.core.orchestration.autonomy.AutonomyPolicy`. When set,
            tools whose category needs approval at the active autonomy level
            are gated through the enforcement chokepoint, and a run with no
            approval channel pauses with ``ApprovalPendingError``. **Left at
            its default**, the agent refuses tools explicitly declared
            ``category="destructive"`` — the model gets an error result naming
            the opt-in — and every other tool, including every plain callable
            and every tool left at the default category, runs exactly as
            before (there is no channel to approve on, so demanding approval
            for every effectful tool would break every existing typed agent). ``None`` is the explicit
            opt-out: no guard, the approval gate inert, the pre-guard
            behaviour. Every other control at the chokepoint (contract, plugin
            capability, budget, rate limit, hooks, audit) applies either way.
        tool_ledger: :class:`~baselith.core.orchestration.idempotency.ToolLedger` to
            record effectful calls in. Defaults to the process-wide ledger
            (:mod:`baselith.core.orchestration.ledger_factory`), which is durable when
            the deployment has Postgres. Given a ``run_id`` on ``run``, every
            tool outside the ``read_only`` category is recorded before it
            executes and its result replayed instead of re-executed on a retry
            of the same run; without one the ledger is inert, because a fresh
            id per attempt is a different call by definition. A plain callable
            is ``destructive`` by default (see
            :class:`~baselith.core.reasoning.react.ToolDefinition`), so tools opt out of
            the ledger by declaring ``read_only``, never by omission.
        tool_timeout: Per-call wall-clock cap in seconds, shrunk further by
            whatever an ambient ``LoopBudget`` has left. ``None`` removes the
            cap, which is how the loop behaved before: a tool that never
            returned pinned the agent, since nothing else in the typed loop
            carries a deadline.
        loop_limits: Caps for the run when no ``LoopBudget`` is ambient (an
            ``Agent.run`` outside an orchestrated request). Left at its
            default, the run gets the orchestrator's own defaults —
            ``budget_usd``, ``max_tool_calls``, and the
            ``ORCHESTRATOR_LOOP_MAX_TOKENS`` / ``ORCHESTRATOR_LOOP_MAX_SECONDS``
            settings — with the iteration cap widened to ``max_iterations``;
            breaching one raises ``BudgetExceededError``. An explicit
            :class:`~baselith.core.orchestration.limits.LoopLimits` replaces those caps;
            ``None`` disables the default budget. Under an ambient budget
            the default and ``None`` reuse it; an explicit ``LoopLimits`` is
            still enforced via a child budget that also charges the ambient.
    """

    def __init__(
        self,
        model: str | None = None,
        *,
        output_type: type[OutputT] | None = None,
        system_prompt: str | None = None,
        tools: Sequence[Callable[..., Any] | ToolDefinition] = (),
        max_retries: int = 2,
        max_iterations: int = 6,
        task_category: str | None = None,
        llm_service: Any | None = None,
        autonomy_policy: Any | None = DEFAULT,
        tool_ledger: ToolLedger | None = None,
        tool_timeout: float | None = DEFAULT_TOOL_TIMEOUT_SECONDS,
        loop_limits: LoopLimits | None = DEFAULT,
        max_identical_calls: int | None = None,
    ) -> None:
        self.model = model
        self.output_type = output_type
        self.system_prompt = system_prompt
        self.max_retries = max_retries
        self.max_iterations = max_iterations
        self.max_identical_calls = max_identical_calls
        self.task_category = task_category
        self.tool_timeout = tool_timeout
        self._llm_service = llm_service
        # Read back by ``_tool_dispatch.gate_context``, which also honours the
        # same attribute set directly on an instance by a host.
        self._guard_destructive = autonomy_policy is DEFAULT
        self._autonomy_policy = None if autonomy_policy is DEFAULT else autonomy_policy
        self._loop_limits = loop_limits
        self._tool_ledger = tool_ledger
        self._tools: dict[str, ToolDefinition] = collect_tools(tools)
        #: Tools kept callable but out of the specs the model is sent (see ``defer_tools``).
        self._deferred: set[str] = set()

    # -- internals ---------------------------------------------------------

    def _service(self) -> Any:
        if self._llm_service is not None:
            return self._llm_service
        from baselith.core.services.llm import get_llm_service

        return get_llm_service()

    @property
    def tool_names(self) -> tuple[str, ...]:
        """Names of the tools this agent can call, in declaration order.

        The public way to ask what an agent is armed with. Without it the only
        answer was ``agent._tools``, which is how the scaffolded project and a
        good deal of test code came to reach into a private dict.
        """
        return tuple(self._tools)

    def defer_tools(self, names: Iterable[str]) -> None:
        """Keep ``names`` callable but leave them out of the specs sent to the model.

        For an agent armed with more tools than a model handles well: the host
        advertises a focused set and reveals the rest on demand (a call to a
        deferred tool still runs, through the same chokepoint). Unknown names
        are ignored.
        """
        self._deferred.update(n for n in names if n in self._tools)

    def reveal_tools(self, names: Iterable[str]) -> tuple[str, ...]:
        """Advertise deferred tools from the next model call on; the names newly shown.

        Under a checkpoint the names are recorded with the call that revealed
        them, so a resumed run reveals them again. Changing the tool list
        between turns of one run invalidates a provider's prompt cache (and, on
        models that carry thinking forward, can be rejected): prefer fixing the
        advertised set with :meth:`defer_tools` before the run.
        """
        shown = tuple(dict.fromkeys(n for n in names if n in self._deferred))
        self._deferred.difference_update(shown)
        note_reveal(self, shown)
        return shown

    def _tool_specs(self) -> list[LLMToolSpec] | None:
        """Tool definitions for the model (deferred ones left out), with their category."""
        if not self._deferred:
            return build_tool_specs(self._tools)
        return build_tool_specs(
            {n: d for n, d in self._tools.items() if n not in self._deferred}
        )

    def _response_format(self) -> ResponseFormat | None:
        if self.output_type is None or not issubclass(self.output_type, BaseModel):
            return None
        return ResponseFormat(
            schema=self.output_type.model_json_schema(),
            name=self.output_type.__name__,
            strict=True,
        )

    def _ledger(self) -> ToolLedger | None:
        """The ledger for this agent: the injected one, or the shared default.

        Body in :func:`baselith.core.agent._tool_ledger.resolve_ledger`
        (extracted for the module size cap).
        """
        return resolve_ledger(self)

    def _parse_output(self, text: str) -> OutputT:
        assert self.output_type is not None
        cleaned = _FENCE_RE.sub("", text.strip()).strip()
        model_cls = cast("type[BaseModel]", self.output_type)
        return cast(OutputT, model_cls.model_validate(json.loads(cleaned)))

    # -- public API --------------------------------------------------------

    async def run(
        self,
        prompt: str,
        *,
        history: Sequence[Message] | None = None,
        run_id: str | None = None,
        checkpoint: CheckpointManager | None = None,
    ) -> AgentResult[OutputT]:
        """Run the agent to completion and return the validated result.

        Drives the tool loop until the model answers without tool calls, then
        (when ``output_type`` is set) validates the answer, feeding validation
        errors back for up to ``max_retries`` correction rounds.

        The conversation is a message history, appended to and never rewritten:
        the assistant turn goes back verbatim, and every tool result of that
        turn returns in one user message as a ``tool_result`` block carrying
        the ``tool_use_id`` it answers and an ``is_error`` flag when the call
        failed.

        Args:
            prompt: The user prompt.
            history: Prior turns of the conversation, oldest first, sent
                verbatim before ``prompt`` (``None`` starts a fresh one). The
                caller's list is not mutated, and ``AgentResult.messages``
                includes these turns. A history ending on an unanswered
                ``tool_use`` raises ``ValueError``.
            run_id: Identifier for this run, shared by every attempt at it.
                **Supplying a stable id across retries is what makes
                deduplication possible at all** — a fresh id per attempt is a
                different run by definition, so the ledger has nothing to match
                and every effectful tool executes again. Calls are keyed by
                their content and occurrence in the run, not their position,
                so a retry whose model asks in a different order still
                replays them. Defaults to ``checkpoint.run_id``; with neither,
                only the tool-hook events get a generated id (``drive_run``).
            checkpoint: Optional
                :class:`~baselith.core.orchestration.checkpoint.CheckpointManager`
                (e.g. from ``init_checkpoint(..., resume=True)``), or a scope
                of one. Each model turn and each approved tool call is
                recorded through its ``run_step``, so a resumed run replays
                the recorded turns without calling the model and the recorded
                observations without calling the tools — even without a
                durable ledger — and continues from the first turn that was
                never recorded (see :mod:`baselith.core.agent._durable_turns`).
                A replayed turn charges no cost or tokens; it still counts as
                an iteration. A turn's calls run in sequence unless
                ``ORCHESTRATOR_DURABLE_PARALLEL`` is on. ``None`` takes the
                one of the durable request the agent runs in, if any.

        Raises:
            ValueError: ``history`` ends on an unanswered ``tool_use``.
            AgentOutputValidationError: ``output_type`` never satisfied.
            RuntimeError: ``max_iterations`` exhausted before a final answer.
            BudgetExceededError: A ``LoopBudget`` cap was hit — the ambient
                one, or the run's default (see ``loop_limits``).
            ApprovalPendingError: A tool needs a human decision that is not
                available yet; the run pauses durably. Only reachable when the
                agent was given an ``autonomy_policy``; without one the
                approval gate is inert (see the constructor).

            ``ApprovalPendingError``, ``BudgetExceededError`` and
            ``CheckpointConflictError`` also end the run when a *tool body*
            raises one (a nested agent that paused for approval, say): they are
            run control, never an error observation the model is asked to retry.
        """
        from baselith.core.agent._loop import drive_run

        with self._bound_budget():
            async with contextlib.aclosing(
                drive_run(
                    self,
                    prompt,
                    history=history,
                    run_id=run_id,
                    checkpoint=checkpoint,
                )
            ) as events:
                async for event in events:
                    if isinstance(event, Completed):
                        return event.result
        raise RuntimeError("Agent loop ended without a result")  # pragma: no cover

    def _bound_budget(self) -> contextlib.AbstractContextManager[Any]:
        """Bind the run's budget (ambient, or the agent's own caps) for a run."""
        from baselith.core.orchestration.budget_context import standalone_budget

        limits = resolve_loop_limits(self._loop_limits, self.max_iterations)
        # Explicit caps hold under an ambient budget too (child budget).
        explicit = self._loop_limits is not DEFAULT and limits is not None
        return standalone_budget(limits, enforce_own=explicit)

    async def _generate(
        self,
        service: Any,
        history: list[Message],
        *,
        specs: list[LLMToolSpec] | None,
        response_format: ResponseFormat | None,
        system: str | None,
        on_text: Callable[[str], None] | None = None,
    ) -> LLMResult:
        """One model round-trip for the conversation so far.

        ``on_text`` receives the turn's text chunk by chunk when the serving
        provider streams (see :mod:`baselith.core.agent._loop`); the result is always
        the whole turn.

        The transport itself — the message API, or the legacy flattened
        transcript for a service that predates it — lives in
        :mod:`baselith.core.services.llm.message_transport`, shared with the ReAct loop
        so the two cannot drift apart.
        """
        return await generate_over_messages(
            service,
            history,
            specs=specs,
            response_format=response_format,
            system=system,
            model=self.model,
            task_category=self.task_category,
            on_text=on_text,
        )

    async def run_stream(self, prompt: str) -> AsyncIterator[str]:
        """Stream the plain-text response token by token.

        Streaming is text-only: combining it with ``output_type`` or tools is
        rejected (validated/structured answers need the complete response).
        """
        if self.output_type is not None:
            raise ValueError("run_stream does not support output_type")
        if self._tools:
            raise ValueError("run_stream does not support tools")
        service = self._service()
        from baselith.core.services.llm._closing import closing_stream

        answer = service.generate_response_stream(
            prompt,
            model=self.model,
            system_prompt=self.system_prompt,
        )
        async with closing_stream(answer):
            async for chunk in answer:
                yield chunk

    async def run_events(
        self,
        prompt: str,
        *,
        history: Sequence[Message] | None = None,
        run_id: str | None = None,
        checkpoint: CheckpointManager | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """Run the agent and yield what happens, as it happens.

        Same loop, arguments and controls as :meth:`run`, observed instead of
        awaited: :class:`~baselith.core.agent.events.TextDelta` for each chunk of the
        model's text (plain-text agents only), ``ToolCallStarted`` /
        ``ToolCallFinished`` around every tool call, and a final
        :class:`~baselith.core.agent.events.Completed` carrying the
        :class:`AgentResult`. An exception does not escape: it is the last
        event, as :class:`~baselith.core.agent.events.Failed`. Cancellation still
        propagates. Text streams **within** a turn when the serving provider
        supports streamed tool calls (``supports_streaming_tools``) and
        ``LLM_STREAM_AGENT_TEXT`` is on: many ``TextDelta`` per turn, each a
        raw chunk. Otherwise the turn's whole text arrives as one
        ``TextDelta``, so a consumer must accept any number of deltas per turn
        and may concatenate them; ``Completed.result.text`` is the
        authoritative consolidated final text. Tool calls are never streamed:
        a call surfaces as ``ToolCallStarted`` once the model has finished
        writing it. When one turn carries several parallel tool calls, every
        ``ToolCallStarted`` precedes execution and the ``ToolCallFinished``
        events arrive only after the whole batch is done.

        A provider failure *before* the first chunk of a turn retries and
        fails over as usual; one *after* text was emitted is never restarted
        (the consumer already rendered it): the run ends with ``Failed``
        carrying :class:`~baselith.core.services.llm.exceptions.StreamInterruptedError`,
        whose ``partial_text`` is what was delivered.

        Leaving the iteration early (``break``/``aclose``) stops the loop:
        no further model call or tool runs.
        """
        from baselith.core.agent._loop import drive_run

        try:
            with self._bound_budget():
                async with contextlib.aclosing(
                    drive_run(
                        self,
                        prompt,
                        history=history,
                        run_id=run_id,
                        checkpoint=checkpoint,
                        stream_text=True,
                    )
                ) as events:
                    async for event in events:
                        yield event
        except Exception as exc:  # surfaced as the final event
            yield Failed(error=exc)
