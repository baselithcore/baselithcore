"""Orchestration and routing configuration (``ORCHESTRATOR_``, ``ROUTER_``).

Loop budgets, checkpointing and tool rate limiting for the agentic loop, plus
the intent router that picks the handler for a request.
"""

from __future__ import annotations

import logging
from types import MappingProxyType
from typing import Final, Literal, Self

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings

from baselith.core.config.overrides import overridable

logger = logging.getLogger(__name__)

RunProfile = Literal["default", "enterprise-secure", "long-running"]
OnError = Literal["open", "closed"]
AutonomyName = Literal["supervised", "semi_autonomous", "fully_autonomous"]

#: What a profile changes. A number the operator sets wins over the profile's.
_PROFILE_NUMBERS: Final = MappingProxyType(
    {
        "long-running": MappingProxyType(
            {
                "loop_max_iterations": 200,
                "loop_max_tool_calls": 500,
                "loop_budget_usd": 10.0,
                "loop_max_tokens": 4_000_000,
                "loop_max_seconds": 14_400.0,
            }
        )
    }
)
#: Protections a profile sets, each at its strictest: a setting beside it that
#: says otherwise is looser.
_PROFILE_PROTECTIONS: Final = MappingProxyType(
    {
        "enterprise-secure": MappingProxyType(
            {
                "autonomy_level": "supervised",
                "tool_ledger_on_error": "closed",
                "moderation_on_error": "closed",
                "tenant_budget_on_error": "closed",
            }
        )
    }
)


class RouterConfig(BaseSettings):
    """Configuration for the Router."""

    model_config = {"env_prefix": "ROUTER_"}

    score_threshold: float = Field(
        default=0.7, description="Minimum similarity score for tool retrieval"
    )
    max_candidates: int = Field(
        default=5, description="Maximum number of agents to return"
    )
    retrieval_limit: int = Field(
        default=50,
        description="Number of entities to retrieve from vector store (N >> K)",
    )


class OrchestrationConfig(BaseSettings):
    """Configuration for the Orchestrator."""

    model_config = {"env_prefix": "ORCHESTRATOR_"}

    default_intent: str = Field(
        default="qa_docs", description="Default intent when classification fails"
    )
    enable_telemetry: bool = Field(
        default=False, description="Whether to record telemetry metrics"
    )
    confidence_threshold: float = Field(
        default=0.6, description="Minimum confidence for LLM classification"
    )

    # == Run policy: one profile, and what may be set beside it ==
    run_profile: RunProfile = Field(
        default="default",
        description="The policy every run starts under: 'default' (the caps below "
        "are defaults a caller may exceed), 'enterprise-secure' (they are "
        "ceilings; supervised; a tool without a category is refused; plugin "
        "permissions are enforced; a ledger, moderation or tenant budget that "
        "cannot answer stops the work) or 'long-running' (higher caps, which are "
        "ceilings). An unknown name stops the start.",
    )
    run_policy_strict: bool = Field(
        default=False,
        description="Refuse a policy value wider than the one above it (tenant, "
        "plugin, agent) instead of ignoring it with a warning.",
    )
    autonomy_level: AutonomyName = Field(
        default="supervised",
        description="Autonomy level of a chat request, and of any orchestrator "
        "built without a policy of its own. 'supervised' asks for approval of "
        "every tool that is not read-only; 'semi_autonomous' of the destructive, "
        "external and self-modifying ones; 'fully_autonomous' of none. Under "
        "'enterprise-secure' it is always 'supervised'.",
    )
    tool_ledger_on_error: OnError = Field(
        default="open",
        description="When the tool ledger cannot be reached: 'open' makes the call "
        "unrecorded, 'closed' does not make a call that has effects (a tool "
        "declared idempotent still runs).",
    )
    moderation_on_error: OnError = Field(
        default="open",
        description="When configured content moderation, or the input taxonomy, "
        "cannot answer: 'open' serves the request unchecked, 'closed' refuses it "
        "with the code provider_unavailable.",
    )
    tenant_budget_on_error: OnError = Field(
        default="open",
        description="When the tenant's spend cannot be read: 'open' makes the "
        "model call, 'closed' refuses it with the code provider_unavailable.",
    )

    # == Agent-loop runtime caps (defaults for ``LoopLimits``) ==
    # These are the production-safe ceilings every request inherits. Both can
    # be disabled with 0 for a deployment that really wants an unbounded loop,
    # and either can still be overridden per request by constructing
    # ``LoopLimits`` explicitly.
    loop_max_iterations: int = Field(
        default=25,
        ge=1,
        description="Iterations of one orchestrated request. Profile "
        "'long-running' sets 200.",
    )
    loop_max_tool_calls: int = Field(
        default=50,
        ge=0,
        description="Tool calls of one orchestrated request. Profile "
        "'long-running' sets 500.",
    )
    loop_budget_usd: float = Field(
        default=0.50,
        ge=0,
        allow_inf_nan=False,
        description="Dollars one orchestrated request may spend on model calls. "
        "Profile 'long-running' sets 10.",
    )
    loop_max_tokens: int = Field(
        default=400_000,
        ge=0,
        description="Cumulative token cap (input + output, every LLM call) for "
        "one orchestrated request. 0 disables the cap.",
    )
    loop_max_seconds: float = Field(
        default=600.0,
        ge=0,
        description="Wall-clock deadline in seconds for one orchestrated "
        "request; also shrinks per-tool/LLM timeouts so a single slow call "
        "cannot outlive it. 0 disables the deadline.",
    )
    context_window_tokens: int = Field(
        default=200_000,
        ge=0,
        description="Model context window, used as the denominator of "
        "LoopBudget.token_pressure() when no token cap is set so context "
        "auto-tuning still has a signal. Left unset, the published window of "
        "the configured model is used when it is known. 0 disables that "
        "fallback.",
    )
    tool_ledger: Literal["auto", "postgres", "memory", "off"] = Field(
        default="auto",
        description="Backing store for the tool idempotency ledger, which "
        "keeps a redelivered or resumed run from repeating an effectful call. "
        "'auto' uses Postgres when POSTGRES_ENABLED, else the in-process "
        "ledger with a warning; 'postgres' requires it and fails loudly "
        "instead of silently deduplicating within one worker only; 'memory' "
        "always uses the in-process ledger (single-worker deployments and "
        "tests); 'off' records nothing, so every retry re-executes every "
        "effectful call.",
    )

    tool_search_above: int = Field(
        default=0,
        ge=0,
        description="With more tools than this, a 'react' run shows the model a "
        "'search_tools' tool in their place and loads the ones it finds, so their "
        "definitions are not sent with every call. Needs a provider with native "
        "tool calling. 0 (default) always shows every tool; 10 to 20 is a "
        "reasonable value with several MCP servers mounted. Turn on "
        "ORCHESTRATOR_TOOL_SEARCH_SEMANTIC too when people write in another language "
        "than the tool descriptions.",
    )
    tool_search_semantic: bool = Field(
        default=False,
        description="Rank the searched tools by meaning, with the embedding model of "
        "the vector store, instead of by keyword. Needed when people write in "
        "another language than the tool descriptions. The model loads on the first "
        "such run; when it cannot, the ranking is by keyword.",
    )

    recovery_sweep_interval_seconds: float = Field(
        default=300.0,
        gt=0,
        description="Interval between background crash-recovery sweeps "
        "(resume interrupted runs + fail wedged ones) when auto resume is on "
        "(see checkpoint_resume_on_startup).",
    )
    recovery_stale_after_seconds: float = Field(
        default=1800.0,
        gt=0,
        description="Progress-silence threshold after which a 'running' "
        "checkpoint is marked failed by the stale-run sweep.",
    )
    recovery_stale_sweep_enabled: bool = Field(
        default=True,
        description="With checkpoint_resume_on_startup off, still sweep every "
        "recovery_sweep_interval_seconds and mark 'running' checkpoints silent "
        "for recovery_stale_after_seconds as failed, so runs orphaned by a "
        "crash are visible instead of 'running' forever. Nothing is resumed. "
        "With resume on, the recovery cycle already includes this sweep.",
    )
    recovery_resume_after_seconds: float = Field(
        default=300.0,
        gt=0,
        description="Minimum progress silence before the recovery sweep "
        "re-enters a 'running' checkpoint that carries no lease (written by a "
        "store without lease support, or before the upgrade). A leased run is "
        "re-entered only once its lease has expired, whatever its silence.",
    )
    recovery_max_resume_attempts: int = Field(
        default=3,
        ge=0,
        description="Times the recovery sweep re-enters a run that completes no "
        "step in between before it marks the run failed with "
        "'resume_attempts_exhausted', so a run that takes its process down "
        "stops coming back. A completed step starts the count again, and a "
        "resume somebody asked for is not counted. With 1, a run that only "
        "shared a process with a crashing one is failed as well. 0 turns the "
        "limit off.",
    )
    checkpoint_lease_seconds: float = Field(
        default=60.0,
        gt=0,
        description="Length of the per-run execution lease. The attempt "
        "executing a run renews it on every tool step and from a heartbeat "
        "every third of this interval; the recovery sweep resumes a run only "
        "once its lease has expired, so a crashed worker's run is picked up "
        "roughly this long after the crash. Replica clocks must agree to well "
        "within it.",
    )

    # == Durable checkpointing / human-in-the-loop ==
    # When enabled, the chat orchestrator is wired with a checkpoint store:
    # every run persists a resumable checkpoint, approval gates pause runs
    # durably (awaiting_approval) instead of failing terminally, and the
    # /approvals API (list / decide / resume) becomes available.
    # On by default: with the 'auto' backend this is Postgres-durable when
    # Postgres storage is enabled, else a bounded in-memory store (durable
    # HITL within the process; capped by checkpoint_memory_max_entries).
    checkpoint_enabled: bool = Field(
        default=True,
        description="Wire a checkpoint store into the chat orchestrator: runs "
        "persist resumable checkpoints, approval gates pause durably and the "
        "/approvals API is mounted.",
    )
    checkpoint_backend: str = Field(
        default="auto",
        description="Checkpoint store backend: 'postgres', 'sqlite', 'memory', "
        "or 'auto' (postgres when Postgres storage is enabled, else memory). "
        "'sqlite' gives durable runs from a single file, with no Postgres — for "
        "development, air-gapped or single-node deployments.",
    )
    checkpoint_sqlite_path: str = Field(
        default="data/checkpoints.db",
        description="Database file for the 'sqlite' checkpoint backend "
        "(durable runs without a Postgres instance; parent directories are "
        "created on first use).",
    )
    checkpoint_resume_on_startup: bool | None = Field(
        default=None,
        description="Start the background recovery sweeps: runs left in the "
        "'running' state by a crash/restart are re-entered, and runs that "
        "stopped making progress are marked failed. Sweeps repeat every "
        "recovery_sweep_interval_seconds (not just at startup); a run is only "
        "re-entered once its lease (checkpoint_lease_seconds) has expired, so "
        "one still executing is left alone. Unset (the default) turns it on "
        "when the checkpoint backend is durable (postgres or sqlite) and off "
        "for memory; true/false force it. Requires checkpoint_enabled; runs "
        "awaiting approval are never auto-resumed.",
    )
    checkpoint_history_enabled: bool = Field(
        default=False,
        description="Also append an immutable snapshot of the checkpoint at "
        "every version (time-travel / state history; requires "
        "checkpoint_enabled).",
    )
    checkpoint_history_limit: int = Field(
        default=200,
        description="Per-run cap on retained history snapshots (newest kept); "
        "0 means unlimited.",
    )
    tool_rate_limit_enabled: bool = Field(
        default=False,
        description="Enforce a sliding-window burst limit on side-effecting "
        "tool invocations (categories destructive/external_side_effect), "
        "keyed (tenant, tool). In-process; off by default.",
    )
    tool_rate_limit_max_calls: int = Field(
        default=30,
        ge=1,
        description="Invocations allowed per (tenant, tool) inside one window.",
    )
    tool_rate_limit_window_seconds: float = Field(
        default=60.0,
        gt=0,
        description="Sliding-window length in seconds for the tool rate limit.",
    )
    checkpoint_memory_max_entries: int = Field(
        default=1000,
        description="Retained-run cap for the in-memory checkpoint backend "
        "(oldest finished runs evicted first). Irrelevant for the Postgres "
        "backend.",
    )
    hitl_callback_threads: int = Field(
        default=8,
        ge=1,
        description="Worker threads for blocking human-in-the-loop callbacks. "
        "They run on a dedicated pool, never the interpreter default one: a "
        "callback waits on a person, and a timed-out one never returns its "
        "thread, so sharing would starve short latency-critical tasks.",
    )
    tool_threads: int | None = Field(
        default=None,
        ge=1,
        description="Worker threads of each dedicated pool a blocking tool call "
        "(a synchronous tool of the agent or ReAct loop, a workflow TOOL node) "
        "and a blocking sandbox run execute on. Unset sizes both like the "
        "interpreter's default pool (cpu_count + 4, at most 32). They never "
        "use that default pool: a burst of one-second tools there delays "
        "every short infrastructure call in the process (DNS, audit "
        "appends) by the length of the queue.",
    )
    durable_parallel: bool = Field(
        default=False,
        description="Run the independent units of a durable (checkpointed) "
        "run concurrently: the branches of a workflow PARALLEL node, the tool "
        "calls of one model turn in the Agent and ReAct loops, and the items "
        "of an ITERATION node that asks for concurrency. Off (the default "
        "until 2.0, when it becomes the default), a durable run executes "
        "them one after the other as before. Replay is unchanged either "
        "way: steps are keyed by their content and occurrence, never by "
        "when they ran, so a run recorded under one setting resumes under "
        "the other.",
    )
    agent_tool_max_depth: int = Field(
        default=3,
        ge=1,
        description="Deployment ceiling on how deeply agents may be nested "
        "through agent_tool(): an agent that calls an agent that calls an "
        "agent... Counted below the agent that started the run, so 3 allows "
        "three levels of nested agents. A wrapper's own max_depth can lower "
        "it, never raise it past this; a call that would go deeper is "
        "refused with an error the calling model can read, not an "
        "exception. Inert unless agent_tool() is used.",
    )
    crew_max_parallel: int = Field(
        default=8,
        ge=1,
        description="Maximum crew tasks executed concurrently under "
        "process='parallel'. Each task is a full LLM call, so an unbounded "
        "fan-out over a caller-supplied task list would open that many "
        "simultaneous provider calls (429 storm + unmetered cost spike).",
    )
    crew_handoff: Literal["raw", "protected", "strict"] = Field(
        default="raw",
        description="How a crew hands one task's output to the next. 'raw' "
        "pastes it into the next prompt unchanged (the default until 2.0, "
        "when 'protected' becomes the default; leaving it unset logs a "
        "warning that says so); "
        "'protected' bounds it to the tool-output budget, runs the "
        "indirect-injection scan (a finding is logged, the text is not "
        "rewritten) and wraps it in the untrusted-content envelope, which "
        "marks it as data and says so to the receiving model. That narrows "
        "what an output can do; it does not guarantee a model will not "
        "follow an instruction inside it. 'strict' is 'protected' plus "
        "withholding every paragraph the scan flags as an instruction to the "
        "model, which is the only mode that keeps such text from reaching it "
        "(a legitimate paragraph that quotes an injection phrase is lost). "
        "A crew can also choose with Crew(..., handoff=...). A durable crew "
        "records the mode it starts under and resumes under it, so changing "
        "this setting never changes a run in flight.",
    )

    @field_validator("crew_handoff", mode="before")
    @classmethod
    def _normalise_crew_handoff(cls, value: object) -> object:
        """Accept ``Protected`` or `` protected `` as ``protected``.

        A security option should not silently stay off because of a capital
        letter in an environment file.
        """
        return value.strip().lower() if isinstance(value, str) else value

    ordered_tool_calls: bool = Field(
        default=True,
        description="Within one model turn, overlap only the tool calls that "
        "cannot disturb each other: read-only tools, and tools declared "
        "concurrent=True. A call with effects (or of a tool that declares no "
        "category) waits for the calls before it and holds back the ones after "
        "it. Off, every call of a turn overlaps.",
    )

    @model_validator(mode="after")
    def _apply_profile(self) -> Self:
        """Fill in what the profile sets and the operator did not.

        Written past ``model_fields_set``, so what the operator chose can still
        be told from what the profile did.
        """
        given = self.model_fields_set
        for name, value in _PROFILE_NUMBERS.get(self.run_profile, {}).items():
            if name not in given:
                self.__dict__[name] = value
        for name, strictest in _PROFILE_PROTECTIONS.get(self.run_profile, {}).items():
            asked = getattr(self, name)
            if name in given and asked != strictest:
                message = (
                    f"ORCHESTRATOR_{name.upper()}={asked} is looser than the "
                    f"{self.run_profile} profile ({strictest})"
                )
                if self.run_policy_strict:
                    raise ValueError(message)
                logger.warning(f"{message}: ignored")
            self.__dict__[name] = strictest
        return self

    # == LLM-summarised history compaction (native agent loop) ==
    compaction_summarize: bool = Field(
        default=False,
        description="When the native agent loop's message history exceeds "
        "BASELITH_REACT_HISTORY_MAX_TOKENS, condense the older complete turns "
        "into one labelled, untrusted summary message with a single LLM call "
        "instead of only truncating block contents. Off by default: it adds "
        "a call per compaction. Any summariser failure falls back to the "
        "deterministic truncation.",
    )
    compaction_summary_model: str = Field(
        default="",
        description="Model for the compaction summary call. Empty uses the "
        "deployment default (or the 'summarization' tier when LLM_ROUTING_"
        "ENABLED); a per-plugin policy pin still decides the provider.",
    )
    compaction_summary_max_tokens: int = Field(
        default=1024,
        ge=64,
        description="Output token cap for one compaction summary.",
    )
    compaction_summary_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        description="Timeout for one compaction summary call; on expiry the "
        "loop falls back to deterministic truncation.",
    )


_router_config: RouterConfig | None = None
_orchestration_config: OrchestrationConfig | None = None


@overridable(RouterConfig)
def get_router_config() -> RouterConfig:
    """Get router configuration."""
    global _router_config
    if _router_config is None:
        _router_config = RouterConfig()
    return _router_config


@overridable(OrchestrationConfig)
def get_orchestration_config() -> OrchestrationConfig:
    """Get orchestration configuration."""
    global _orchestration_config
    if _orchestration_config is None:
        _orchestration_config = OrchestrationConfig()
    return _orchestration_config
