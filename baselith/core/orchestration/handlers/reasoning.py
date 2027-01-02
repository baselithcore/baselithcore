"""
Reasoning Handler.

Orchestrates complex logical reasoning using Tree-of-Thought flows.
"""

from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration._categories import UNDECLARED_DESTRUCTIVE
from baselith.core.orchestration.checkpoint_inputs import UNRESOLVED_TOOLS_KEY
from baselith.core.orchestration.enforcement import enforce_iteration
from baselith.core.orchestration.handlers import BaseFlowHandler
from baselith.core.orchestration.run_failure import (
    ERROR_CODE_KEY,
    INVALID_REQUEST,
    PROVIDER_UNAVAILABLE,
    failure_code,
    failure_text,
    steers_run,
)
from baselith.core.reasoning.tot.answer import compose_answer
from baselith.core.reasoning.tot.engine import TreeOfThoughtsAsync
from baselith.core.services.llm import get_llm_service

logger = get_logger(__name__)

#: Tree-of-Thoughts search strategies the engine implements.
TOT_STRATEGIES: frozenset[str] = frozenset({"bfs", "mcts"})
#: Tool-driven strategies; each needs its inputs on the context.
TOOL_STRATEGIES: frozenset[str] = frozenset({"react", "parallel_tools"})
#: Every value ``context["strategy"]`` may take (``"dfs"`` reads as ``"bfs"``).
SUPPORTED_STRATEGIES: frozenset[str] = TOT_STRATEGIES | TOOL_STRATEGIES | {"dfs"}


class ReasoningHandler(BaseFlowHandler):
    """
    Handler for 'complex_reasoning' intent using Tree of Thoughts.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._llm_service: Any | None = None
        self._tot_engine: TreeOfThoughtsAsync | None = None

    @property
    def llm_service(self) -> Any:
        """Lazy load the LLM service."""
        if self._llm_service is None:
            self._llm_service = get_llm_service()
        return self._llm_service

    @property
    def tot_engine(self) -> TreeOfThoughtsAsync:
        """Lazy load the ToT engine."""
        if self._tot_engine is None:
            self._tot_engine = TreeOfThoughtsAsync(llm_service=self.llm_service)
        return self._tot_engine

    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        """
        Process a complex logical task with a selectable reasoning strategy.

        ``context["strategy"]`` picks the engine:

        * ``"react"`` — explicit Thought/Action/Observation loop
          (:class:`~baselith.core.reasoning.react.ReActAgent`), over the tools
          in ``context["react_tools"]``. When the caller supplies none (the key
          is absent or ``None``) and ``MCP_SERVERS`` mounted external servers
          at startup, their tools are used instead — each under its server's
          autonomy category, through the same gates as any other tool.
        * ``"parallel_tools"`` — concurrent execution of independent tool calls
          (:class:`~baselith.core.orchestration.parallel.ParallelToolExecutor`), from
          ``context["tool_calls"]`` + ``context["tool_registry"]``.
        * ``"bfs"`` / ``"mcts"`` — Tree of Thoughts (default: ``TOT_STRATEGY``).
          The retired ``"dfs"`` reads as ``"bfs"``.

        An unknown strategy is rejected with an error result. A tool strategy
        whose inputs are missing falls back to Tree of Thoughts with the
        configured default; ``metadata["strategy"]`` always names the strategy
        that actually ran, and ``metadata["requested_strategy"]`` records a
        request that was not honoured.

        Args:
            query: The complex logical problem description.
            context: Search/strategy params (``strategy``, ``k``, ``max_steps``,
                and the tool inputs for the react / parallel strategies).

        Returns:
            Dict[str, Any]: Solution result with reasoning steps and metadata.
        """
        try:
            # DEBUG, truncated: the raw user query is free-text PII — it must
            # not land in INFO-level aggregated logs.
            logger.debug(f"Starting reasoning for query: {query[:80]}")

            # Count this reasoning flow against the per-request loop budget
            # (fail-closed): raises BudgetExceededError when the iteration cap
            # is reached, which ends the run as a budget refusal.
            enforce_iteration(context)

            requested = context.get("strategy")
            if requested is not None and requested not in SUPPORTED_STRATEGIES:
                logger.warning("reasoning_strategy_unsupported strategy=%r", requested)
                return {
                    "response": f"Unsupported reasoning strategy: {requested!r}.",
                    "error": True,
                    ERROR_CODE_KEY: INVALID_REQUEST,
                    "metadata": {
                        "error": "unsupported_strategy",
                        "requested_strategy": requested,
                        "supported_strategies": sorted(SUPPORTED_STRATEGIES),
                    },
                }
            if requested == "react":
                react_tools = context.get("react_tools")
                if react_tools is None and not context.get(UNRESOLVED_TOOLS_KEY):
                    # A resumed run whose own tools could not be rebuilt must not
                    # quietly swap in different ones: only a run that named none.
                    react_tools = await self._mounted_mcp_tools()
                if react_tools:
                    return await self._run_react(query, context, react_tools)
            if requested == "parallel_tools" and context.get("tool_calls"):
                return await self._run_parallel_tools(query, context)
            unresolved = context.get(UNRESOLVED_TOOLS_KEY)
            if requested in TOOL_STRATEGIES and unresolved:
                # A resumed run whose tools could not be rebuilt: answering
                # with a different engine would be a different run.
                return {
                    "response": "This run cannot be resumed: its tools are "
                    "not available in this process.",
                    "error": True,
                    "metadata": {
                        "error": "resume_tools_unresolved",
                        "requested_strategy": requested,
                        "unresolved_tools": list(unresolved),
                    },
                }
            if requested in TOOL_STRATEGIES:
                logger.warning(
                    "reasoning_strategy_inputs_missing strategy=%s; running ToT",
                    requested,
                )
            return await self._run_tot(query, context, requested)

        except Exception as e:
            if steers_run(e):
                # A durable HITL pause, a run another executor now owns or an
                # exhausted budget: the execution mixin ends or parks the run.
                raise
            logger.error(f"Error in Reasoning Handler: {e}")
            return {
                "response": "Sorry, an error occurred during reasoning.",
                "error": True,
                ERROR_CODE_KEY: failure_code(e),
                "metadata": {"error": failure_text(e)},
            }

    async def _run_tot(
        self, query: str, context: dict[str, Any], requested: str | None = None
    ) -> dict[str, Any]:
        """Tree-of-Thoughts search (the default strategy).

        ``requested`` is the validated ``context["strategy"]``: a ToT strategy
        is used as-is (``"dfs"`` as ``"bfs"``); ``None`` or an unmet tool
        strategy runs the configured default.
        """
        # The engine is tuned only through arguments; the handler is where the
        # TOT_* settings become the defaults a request can still override.
        from baselith.core.config.reasoning import get_reasoning_config

        tot_config = get_reasoning_config()
        k = context.get("k", tot_config.branching_factor)
        max_steps = context.get("max_steps", tot_config.max_depth)
        if requested == "dfs":
            strategy = "bfs"
        elif requested in TOT_STRATEGIES:
            strategy = str(requested)
        else:
            strategy = tot_config.strategy

        # Durable under the run's checkpoint: each generation and evaluation
        # call is a recorded step, so a resumed search rebuilds the same tree
        # without paying for it again (see baselith.core.reasoning.tot.durable).
        result = await self.tot_engine.solve(
            problem=query,
            k=k,
            max_steps=max_steps,
            strategy=strategy,
            checkpoint=context.get("checkpoint"),
        )

        # The search ends on a thought (one step of plan), not on an answer:
        # write the answer the person reads from the path that led to it.
        best_thought = result.get("solution", "No solution found.")
        steps = result.get("steps", [])
        answer, source = (
            await compose_answer(self.llm_service, query, result)
            if tot_config.answer_synthesis
            else ("", "none")
        )
        metadata: dict[str, Any] = {
            "reasoning_steps": len(steps),
            "strategy": strategy,
            "answer": source if answer else "thought",
        }
        if requested is not None and requested != strategy:
            metadata["requested_strategy"] = requested
        return {
            "response": answer or best_thought,
            "best_thought": best_thought,
            "steps": steps,
            "tree_data": result.get("tree_data"),
            "metadata": metadata,
        }

    async def _mounted_mcp_tools(self) -> list[Any]:
        """The tools of the MCP servers the application mounted at startup.

        Empty when no server is mounted (``MCP_SERVERS`` unset), which is the
        default. The MCP package is imported here, on the one request shape
        that needs it, never at startup. A failure to list the tools is logged
        and reads as "none", so the request falls back to Tree of Thoughts as
        before.
        """
        try:
            from baselith.core.mcp.declarative import mounted_tool_fns

            tools: list[Any] = await mounted_tool_fns()
        except Exception as exc:
            logger.warning("react_mounted_mcp_tools_failed error=%s", exc)
            return []
        if tools:
            logger.info("react_tools_from_mcp_servers count=%d", len(tools))
        return tools

    async def _run_react(
        self,
        query: str,
        context: dict[str, Any],
        react_tools: list[Any] | None = None,
    ) -> dict[str, Any]:
        """Run the ReAct loop over the tools provided on the context.

        ``context["react_tools"]`` is a list of
        :class:`~baselith.core.reasoning.react.ToolDefinition` (or, when the
        caller named none, the mounted MCP servers' tools, passed as
        ``react_tools``). When the orchestrator
        exposes a skill service, the agent additionally gets the
        ``activate_skill`` tool plus the skill catalog in its system prompt
        (progressive disclosure: bodies load only on activation).
        """
        from baselith.core.reasoning.react import ReActAgent

        tools = list(context["react_tools"] if react_tools is None else react_tools)
        tools = self._behind_search(tools, context.get("contract_validator"))
        prompt_extra = context.get("system_prompt_extra", "")
        skill_service = context.get("skill_service")
        if skill_service is not None:
            tools.append(self._build_skill_tool(tools, context))
            catalog = context.get("skills_catalog") or skill_service.render_catalog(
                query=query
            )
            if catalog:
                prompt_extra = f"{prompt_extra}\n\n{catalog}".strip()

        # Bounded tool execution in the orchestrated path: a hung tool must
        # not hang the whole request. Overridable per-request via context.
        # native_tools: None auto-detects the structured tool-calling loop
        # (LLMConfig.enable_native_tools + provider support); a bool forces it.
        # The agent inherits the per-request autonomy policy, contract,
        # budget and checkpoint from the context, so ReAct tool calls get the
        # same gating and caps as the parallel path.
        agent = ReActAgent(
            tools=tools,
            max_iterations=context.get("max_iterations", 5),
            llm_service=self.llm_service,
            system_prompt_extra=prompt_extra,
            tool_timeout=context.get("tool_timeout", 120.0),
            tool_retries=context.get("tool_retries", 1),
            native_tools=context.get("native_tools"),
            autonomy_policy=context.get("autonomy_policy"),
            human_intervention=context.get("human_intervention"),
            contract_validator=context.get("contract_validator"),
            loop_budget=context.get("loop_budget"),
            checkpoint=context.get("checkpoint"),
            max_consecutive_tool_failures=context.get(
                "max_consecutive_tool_failures", 3
            ),
        )
        context_agent_id = context.get("agent_id")
        if isinstance(context_agent_id, str) and context_agent_id:
            # An agent_id on the orchestration context wins for the hook events.
            agent.agent_id = context_agent_id
        result = await agent.run(query)
        response: dict[str, Any] = {
            "response": result.final_answer,
            "steps": [str(step) for step in result.trace],
            "metadata": {
                "strategy": "react",
                "iterations": result.iterations_used,
                "hit_limit": result.hit_limit,
            },
        }
        if result.history_shortened:
            # The answer was given without everything the run had found.
            response["metadata"]["history_shortened"] = result.history_shortened
            response["metadata"]["user_text_cut"] = result.user_text_cut
        if result.error is not None:
            # An LLM outage is a failed request, not an answer: flag it so the
            # orchestrator and callers do not record it as a successful turn.
            response["error"] = True
            response[ERROR_CODE_KEY] = PROVIDER_UNAVAILABLE
            response["metadata"]["error"] = result.error
        return response

    def _behind_search(self, tools: list[Any], contract: Any | None) -> list[Any]:
        """``tools``, made searchable when they are more than a model should see.

        Off unless ``ORCHESTRATOR_TOOL_SEARCH_ABOVE`` is set. Every tool stays
        shown when the search tool could not be called: a contract does not allow
        it, or another tool has its name.
        """
        from baselith.core.config.orchestration import get_orchestration_config

        config = get_orchestration_config()
        if not config.tool_search_above or len(tools) <= config.tool_search_above:
            return tools
        from baselith.core.reasoning.tool_search import (
            SEARCH_TOOL_NAME,
            search_tool,
            searchable,
        )

        hidden = searchable(tools)
        refusal = ""
        if any(tool.name == SEARCH_TOOL_NAME for tool in hidden):
            refusal = "name_taken"
        elif contract is not None:
            from baselith.core.orchestration.contract import ContractViolationError

            try:
                contract.check_tool_call(SEARCH_TOOL_NAME)
            except ContractViolationError:
                refusal = "not_in_contract"
        if refusal:
            logger.warning(
                "react_tool_search_off reason=%s tool=%s", refusal, SEARCH_TOOL_NAME
            )
            return tools
        embedder = None
        if config.tool_search_semantic:
            from baselith.core.nlp import LazyEmbedder, get_embedder

            embedder = LazyEmbedder(get_embedder, None)
        return [*hidden, search_tool(hidden, embedder)]

    def _build_skill_tool(self, tools: list[Any], context: dict[str, Any]) -> Any:
        """Build the ``activate_skill`` ToolDefinition for the ReAct loop.

        The activation callable inherits the request's approval channel and
        validates a skill's declared ``tools`` against the ones actually
        available in this run.
        """
        from baselith.core.plugins.skills_service import (
            ACTIVATE_SKILL_TOOL_DESCRIPTION,
            ACTIVATE_SKILL_TOOL_NAME,
            make_activation_tool_fn,
        )
        from baselith.core.reasoning.react import ToolDefinition

        return ToolDefinition(
            name=ACTIVATE_SKILL_TOOL_NAME,
            fn=make_activation_tool_fn(
                context["skill_service"],
                human_intervention=context.get("human_intervention"),
                available_tools=[t.name for t in tools],
            ),
            description=ACTIVATE_SKILL_TOOL_DESCRIPTION,
            # Loads skill instructions into context; no side effects.
            category="read_only",
        )

    async def _run_parallel_tools(
        self, query: str, context: dict[str, Any]
    ) -> dict[str, Any]:
        """Execute independent tool calls concurrently.

        ``context["tool_calls"]`` is a list of
        :class:`~baselith.core.orchestration.parallel.ToolCall`; ``context["tool_registry"]``
        maps tool names to callables and ``context["tool_categories"]`` maps
        tool names to their autonomy category (read_only | mutating |
        destructive | external_side_effect); ``context["tool_scopes"]`` maps
        the ones that need it to the scope a delegation must hold. The executor is wired with the
        per-request autonomy policy, budget, and contract from the context, so
        the same gating and caps apply as in the main loop. Tools without a
        declared category default to ``destructive`` (fail-safe: gated for
        approval) — a warning is logged when that happens. A skill
        service on the context adds ``activate_skill`` unless the caller
        already registered a tool with that name.
        """
        from baselith.core.orchestration.hook_identity import run_id_of
        from baselith.core.orchestration.parallel import ParallelToolExecutor

        # The hook events' ids: an agent_id already on the orchestration
        # context wins (the executor falls back to the contract's name), and
        # the run is the request's run, never a scope's ledger id.
        agent_id = context.get("agent_id")
        run_id = context.get("run_id")
        executor = ParallelToolExecutor(
            autonomy_policy=context.get("autonomy_policy"),
            human_intervention=context.get("human_intervention"),
            loop_budget=context.get("loop_budget"),
            contract_validator=context.get("contract_validator"),
            agent_id=agent_id if isinstance(agent_id, str) and agent_id else None,
            run_id=(
                run_id
                if isinstance(run_id, str) and run_id
                else run_id_of(context.get("checkpoint"))
            ),
        )
        registry_map = dict(context.get("tool_registry") or {})
        skill_service = context.get("skill_service")
        if skill_service is not None and "activate_skill" not in registry_map:
            from baselith.core.plugins.skills_service import make_activation_tool_fn

            registry_map["activate_skill"] = make_activation_tool_fn(
                skill_service,
                human_intervention=context.get("human_intervention"),
                available_tools=list(registry_map),
            )
        categories = dict(context.get("tool_categories") or {})
        # The injected activation tool only loads skill instructions into
        # context — side-effect-free by construction.
        categories.setdefault("activate_skill", "read_only")
        scopes = context.get("tool_scopes") or {}
        undeclared = [n for n in registry_map if n not in categories]
        if undeclared and context.get("autonomy_policy") is not None:
            logger.warning(
                "parallel_tools: %d tool(s) registered without a declared "
                "autonomy category; defaulting to 'destructive' (fail-safe: "
                "gated for approval). Declare 'read_only' explicitly for "
                "side-effect-free tools: %s",
                len(undeclared),
                sorted(undeclared),
            )
        for name, fn in registry_map.items():
            executor.register_tool(
                name,
                fn,
                category=categories.get(name, UNDECLARED_DESTRUCTIVE),
                required_scope=scopes.get(name),
            )

        results = await executor.execute_parallel(context["tool_calls"])
        outputs = {
            r.call_id: (r.result if r.success else f"ERROR: {r.error}") for r in results
        }
        return {
            "response": outputs,
            "steps": [
                f"{r.tool_name}({r.call_id}): "
                f"{'ok' if r.success else 'failed'} in {r.execution_time_ms:.1f}ms"
                for r in results
            ],
            "metadata": {
                "strategy": "parallel_tools",
                "tool_count": len(results),
                "success": all(r.success for r in results),
            },
        }
