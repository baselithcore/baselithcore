"""Loops the scan finds that do not execute an agent's run, and why not.

A loop belongs here when the guarantees are not its to give: it serves one call
of a loop in the matrix, it drives work that does not belong to a request, or it
never asks a model anything and only looks as if it might. A loop that decides
what an agent does next belongs in the matrix instead.
"""

from __future__ import annotations

_LLM = "baselith/core/services/llm"

ONE_MODEL_CALL = (
    "It repeats one model call until it has an answer: a retry, a fallback, a "
    "shorter prompt. The loop that asked sees one call."
)
ONE_TOOL_CALL = (
    "It carries one call to an MCP server and back, reads a list page by page, or "
    "wraps each remote tool as one a gated loop can call."
)
MEASUREMENT = (
    "It tests or scores a system from outside: an evaluation or a probe, run by "
    "hand or by a job, with no user's request behind it."
)
MAINTENANCE = (
    "It condenses memory or foresees states with one independent model call per "
    "item; no answer decides what is asked next."
)
NO_AGENT_INSIDE = (
    "What it repeats is a handler, a batch, a route or a timer given by other code. "
    "No agent runs in it."
)

OTHER_LOOPS: dict[str, tuple[str, ...]] = {
    ONE_MODEL_CALL: (
        "baselith/core/cache/single_flight.py::RedisSingleFlight.do",
        "baselith/core/cache/single_flight.py::SingleFlight.do",
        "baselith/core/orchestration/handlers/rag_stream.py::"
        "StandardRagStreamHandler.handle",
        "baselith/core/reasoning/overflow_recovery.py::send_shortening",
        f"{_LLM}/_stream_fallback.py::open_stream",
        f"{_LLM}/batch.py::_sequential_fallback",
        f"{_LLM}/fallback_runtime.py::maybe_run_messages_with_fallback",
        f"{_LLM}/fallback_runtime.py::maybe_run_structured_with_fallback",
        f"{_LLM}/fallback_runtime.py::run_with_fallback",
        f"{_LLM}/typed.py::generate_typed",
        "baselith/plugins/coding_agent/llm.py::_schema_bound",
        # Asks again for a test file that checks nothing, within one attempt of
        # the verified loop.
        "baselith/plugins/coding_agent/runner/flows.py::_code_or_both",
    ),
    ONE_TOOL_CALL: (
        "baselith/core/mcp/client_operations.py::OperationsMixin._list_paginated",
        "baselith/core/mcp/client_operations.py::OperationsMixin._round_trip",
        "baselith/core/mcp/declarative.py::make_mcp_tool_fns",
        "baselith/core/mcp/declarative.py::mounted_tool_fns",
        "baselith/core/mcp/http_client_transport.py::HTTPClientTransport._drain_sse",
        "baselith/core/mcp/http_client_transport.py::"
        "HTTPClientTransport._reply_from_json",
        "baselith/core/mcp/http_client_transport.py::"
        "HTTPClientTransport._send_with_retry",
        "baselith/core/mcp/stdio_client_transport.py::read_response",
        "baselith/core/mcp/task_handlers.py::TaskHandlerMixin._drive_work",
    ),
    MEASUREMENT: (
        "baselith/core/adversarial/boundary.py::BoundaryTester.run_all_tests",
        "baselith/core/adversarial/red_team.py::RedTeamAgent._execute_attacks",
        "baselith/core/adversarial/red_team.py::RedTeamAgent.attack",
        "baselith/core/adversarial/red_team.py::RedTeamAgent.quick_scan",
        "baselith/core/adversarial/traps.py::HallucinationTrap.run_all_traps",
        "baselith/core/evaluation/bake_off.py::run_bake_off",
        "baselith/core/evaluation/online_fleet.py::FleetQualityMonitor.run",
        "baselith/core/evaluation/prompt_eval.py::PromptEvaluator.run",
        # Rewrites prompts from recorded failures, in a job of its own.
        "baselith/core/optimization/refinement/stages.py::Author._author",
    ),
    MAINTENANCE: (
        "baselith/core/memory/compression.py::MemoryCompressor.compress",
        "baselith/core/memory/hierarchy.py::HierarchicalMemory.consolidate_stm",
        "baselith/core/world_model/state_predictor.py::StatePredictor.compare_outcomes",
        "baselith/core/world_model/state_predictor.py::StatePredictor.predict_sequence",
    ),
    NO_AGENT_INSIDE: (
        "baselith/core/events/bus.py::EventBus.emit",
        "baselith/core/plugin_updates/_schedule.py::run_periodic",
        "baselith/core/plugin_updates/apply/health.py::wait_until_healthy",
        "baselith/core/plugin_updates/apply/updater.py::serve",
        "baselith/core/plugins/_route_guard.py::_guard.guarded_low_priority",
        "baselith/core/plugins/_route_guard.py::guard_new_routes",
        "baselith/core/plugins/app_setup.py::apply_plugin_app_middleware",
        "baselith/core/services/inference/_batching.py::map_batches",
        "baselith/core/utils/fanout.py::run_fanout",
        "baselith/core/workflows/service.py::WorkflowService.start",
    ),
}
