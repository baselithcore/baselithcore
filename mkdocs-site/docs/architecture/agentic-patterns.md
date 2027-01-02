---
title: Agentic Patterns
description: Agentic patterns implemented in BaselithCore
---

BaselithCore implements **20+ agentic design patterns** organized into 7 categories. Each pattern has a dedicated module in `baselith/core/`.

---

## Pattern Overview

!!! info "Importing a primitive is cheap"
    `baselith.core.orchestration` resolves its exports on first access, so reaching one
    primitive — `AutonomyPolicy`, `LoopBudget`, a checkpoint store — no longer
    imports the whole handler graph and the LLM service behind it. Likewise
    `SwarmHandler` is bound on first access from the handlers package, so
    resolving a built-in handler no longer loads the swarm package. The map
    below still describes what each module does; it no longer describes what
    importing one of them costs. See
    [import-time laziness](../advanced/lazy-loading.md#import-time-laziness).

The **agentic patterns** are organized into 7 functional categories:

| #   | Pattern                | Category       | Module              | Brief Description                         |
| --- | ---------------------- | -------------- | ------------------- | ----------------------------------------- |
| 1   | **Reflection**         | Control        | `baselith/core/reflection/`  | Self-evaluation and response refinement   |
| 2   | **Guardrails**         | Control        | `baselith/core/guardrails/`  | Input/output protection (security)        |
| 3   | **Goals**              | Control        | `baselith/plugins/goals/`    | Goal tracking with success criteria       |
| 4   | **Planning**           | Logic          | `baselith/core/planning/`    | Task decomposition into steps             |
| 5   | **Reasoning (ToT)**    | Logic          | `baselith/core/reasoning/`   | Chain/Tree-of-Thought reasoning           |
| 6   | **Self-Correction**    | Logic          | `baselith/core/reasoning/`   | Auto-correction of errors                 |
| 7   | **Swarm Intelligence** | Social         | `baselith/core/swarm/`       | Multi-agent coordination                  |
| 8   | **A2A Protocol**       | Social         | `baselith/core/a2a/`         | Agent-to-agent communication              |
| 9   | **Human-in-the-Loop**  | Social         | `baselith/core/human/`       | Human intervention for critical decisions |
| 10  | **MCP Integration**    | Social         | `baselith/core/mcp/`         | Tool calling via Model Context Protocol   |
| 11  | **World Model**        | World          | `baselith/core/world_model/` | World state representation                |
| 12  | **Exploration**        | World          | `baselith/core/exploration/` | Autonomous information exploration        |
| 13  | **Adversarial**        | World          | `baselith/core/adversarial/` | Adversarial scenario simulation           |
| 14  | **Personas**           | Identity       | `baselith/core/personas/`    | Configurable personalities                |
| 15  | **Meta-Agent**         | Identity       | `baselith/core/meta/`        | Agent coordinating other agents           |
| 16  | **Learning Loop**      | Learning       | `baselith/core/learning/`    | Continuous learning from interactions     |
| 17  | **Evolution**          | Learning       | `baselith/core/learning/`    | Evolutionary prompt improvement           |
| 18  | **Auto Fine-Tuning**   | Learning       | `baselith/core/finetuning/`  | Automatic fine-tuning from feedback       |
| 19  | **Memory Tiering**     | Infrastructure | `baselith/core/memory/`      | Multi-level memory system                 |
| 20  | **Multi-Tenancy**      | Infrastructure | `baselith/core/context.py`   | Data isolation between tenants            |
| 21  | **Task Queue**         | Infrastructure | `baselith/core/task_queue/`  | Distributed queues for async jobs         |
| 22  | **Evaluation**         | Infrastructure | `baselith/core/evaluation/`          | LLM response quality evaluation; sampled online evaluation of production flows |

!!! note "In the running app versus in the library"
    A pattern having a module does not mean the default app runs it. These are
    **library APIs** — no route, handler registration, startup hook or
    scheduler reaches them until host or plugin code calls them:
    `baselith/core/reflection/`, `baselith/core/planning/`, `baselith/core/world_model/` (except the
    signed-mandate and payment chain the `payments` plugin builds on),
    `baselith/core/exploration/`, `baselith/core/adversarial/`, `baselith/core/meta/`, `baselith/core/human/`
    (the orchestrator the chat service builds has no `HumanIntervention`;
    approvals go through the durable `/approvals` path), and `baselith/core/learning/`
    (`EvolutionService` starts at boot only when a plugin lists `evolution` in
    `required_resources`). In memory, the chat loop uses `AgentMemory` — not
    `HierarchicalMemory`, the scratchpad or a graph provider. Each module page
    carries the same note with its opt-in.

### Distribution by Category

- **Control**: 3 patterns (Reflection, Guardrails, Goals)
- **Logic**: 3 patterns (Planning, Reasoning, Self-Correction)
- **Social**: 4 patterns (Swarm, A2A, Human-in-Loop, MCP)
- **World**: 3 patterns (World Model, Exploration, Adversarial)
- **Identity**: 2 patterns (Personas, Meta-Agent)
- **Learning**: 3 patterns (Learning, Evolution, Fine-Tuning)
- **Infrastructure**: 4 patterns (Memory, Multi-Tenancy, Task Queue, Evaluation)

**Total**: 20+ agentic patterns

---

## Control Patterns

### Reflection

**Module**: `baselith/core/reflection/`

The agent evaluates and improves its own responses through a self-evaluation loop.

```python
from baselith.core.reflection import ReflectionAgent, DefaultEvaluator, DefaultRefiner

# ReflectionAgent requires an evaluator and a refiner
agent = ReflectionAgent(evaluator=DefaultEvaluator(), refiner=DefaultRefiner())

# Evaluate, then iteratively refine until the quality threshold is met.
# reflect() returns (final_response, final_evaluation, iterations_used).
final_response, evaluation, iterations = await agent.reflect(
    response=initial_response,
    query=query,
)

# Or run the steps manually
evaluation = await agent.evaluate(response=initial_response, query=query)
if evaluation.score < 0.8:
    refined = await agent.refine(
        response=initial_response,
        feedback=evaluation.feedback,
        query=query,
    )
```

**Components**:

| File            | Description                                            |
| --------------- | ----------------------------------------------------- |
| `agent.py`      | `ReflectionAgent` (orchestrates evaluate/refine loop) |
| `evaluators.py` | `SelfEvaluator` protocol + `DefaultEvaluator`         |
| `refiners.py`   | `Refiner` protocol + `DefaultRefiner`                 |
| `protocols.py`  | Interfaces                                             |

---

### Guardrails

**Module**: `baselith/core/guardrails/`

Input/output protection for security and quality.

```python
from baselith.core.guardrails import InputGuard, OutputGuard

input_guard = InputGuard()
output_guard = OutputGuard()

# Validate user input; the orchestrator's guard_input_async adds the
# opt-in moderation and LLM-taxonomy layers on top of this regex layer
result = input_guard.validate(user_input)
if not result.is_valid:
    return "Invalid input: " + (result.blocked_reason or "blocked")

clean_input = result.sanitized_input or user_input

# Process...
response = await agent.generate_response(clean_input)

# Filter output before sending
output = output_guard.filter(response)
safe_output = output.filtered_output
```

**Input Checks**:

- Injection detection (prompt injection, jailbreak)
- PII detection and masking
- Toxic content filtering

**Output Checks**:

- Hallucination detection
- Sensitive data leakage
- Format validation

!!! note "Applied in the loop — streaming included"
    `Orchestrator.process` runs both guards automatically
    (`baselith/core/orchestration/guard_pipeline.py`), and `process_stream` — which
    binds the same per-request `LoopBudget`, tenant guard and memory recall
    around a stream handler (`baselith/core/orchestration/mixins/_streaming.py`) —
    filters streamed chunks through `guard_stream`
    (`baselith/core/orchestration/stream_guard.py`) with a holdback window, so
    redaction patterns split across chunk boundaries are still caught (the window
    is re-filtered every 64 characters, not every chunk); a token still growing
    at the live edge and an open private-key block are held whole, so secrets
    longer than the window are redacted as well. The
    inbound gate (`guard_input_async`) also layers **content moderation**
    (`baselith/core/guardrails/moderation.py`, fail-open) on top of the regex guard
    when `BASELITH_MODERATION_PROVIDER` names a provider; a surface that
    validates before handing off (the chat service) reuses the same compiled
    `InputGuard` through `get_input_guard()` rather than building one per
    request. Moderation of the
    **output** side is a second opt-in (`BASELITH_MODERATION_OUTPUT=true` —
    one extra moderation call per response): `guard_output_async` replaces a
    flagged final response, and `moderate_stream` re-checks the stream every
    512 buffered characters (a window of those plus the previous 512, not the
    whole answer so far), aborting a flagged stream (text already emitted
    cannot be recalled). See
    [Orchestration › Content guard pipeline](../core-modules/orchestration.md#content-guard-pipeline-guard_pipelinepy)
    and [Guardrails › Content Moderation](../core-modules/guardrails.md#content-moderation).

!!! note "Retrieved documents and recalled memories are data, not instructions"
    The RAG handler scans every retrieved chunk with `scan_external_content`
    and wraps it in the same untrusted envelope used for tool output
    (`wrap_untrusted`, tool name `document_retrieval`); the `Source [id]:`
    label stays outside the envelope so answers can still cite it. The
    system prompt carries `RAG_CONTEXT_IS_DATA_RULE`. Recalled memories are
    scanned too and injected as one `memory_recall` envelope (the swarm sub-task prompt included), and replayed
    conversation history (`history_text` in the RAG prompt,
    `recent_history` on the context) as one `conversation_history` envelope
    via `render_history_context`. A poisoned document, memory or earlier turn
    therefore reaches the model as quoted data, never as an instruction. The
    scans are pure CPU, so past 2 048 characters of chunks or history the
    handler runs them in a worker thread rather than on the event loop. See
    [Orchestration › Untrusted-output envelope](../core-modules/orchestration.md#untrusted-output-envelope).
    Queries are embedded with the index's own model
    (`VectorStoreConfig.embedding_model`), through the remote embedding server
    when one is configured.

---

### Goals

**Module**: `baselith/plugins/goals/`

Goal tracking with progress and explicit success criteria. Moved to `plugins/` per the Core Sacro Rule (domain logic lives in plugins).

```python
from baselith.plugins.goals import GoalTracker, Goal, GoalStatus

tracker = GoalTracker()

# Define a goal (id and title are required); criteria start unmet
main_goal = Goal(
    id="analyze_market",
    title="Analyze market trends",
    success_criteria=["data_collected", "trends_identified", "report_generated"],
)
await tracker.add(main_goal)

# Report progress as work lands (0.0-1.0; the first update moves the goal to IN_PROGRESS)
await tracker.update_progress("analyze_market", 0.5)
main_goal.criteria_met["data_collected"] = True

# Close it out once every criterion is met, or record a failure with a reason
if tracker.validate_criteria("analyze_market"):
    await tracker.complete("analyze_market")
else:
    await tracker.fail("analyze_market", reason="report not generated")

tracker.get_active()   # goals still IN_PROGRESS
tracker.get_summary()  # {"total": ..., "completed": ..., "in_progress": ..., "failed": ...}
```

`Goal.status` is a `GoalStatus` (`NOT_STARTED`, `IN_PROGRESS`, `COMPLETED`,
`FAILED`, `ABANDONED`); `tracker.get(goal_id)` returns the tracked `Goal` or
`None`.

!!! note "No core shim"
    The `core.goals` re-export shim was removed in 1.0; import `baselith.plugins.goals`.

---

## Logic Patterns

### Planning

**Module**: `baselith/core/planning/`

Decomposition of complex tasks into executable steps. Plans can be converted to executable workflows via `plan_to_workflow()`.

```python
from baselith.core.planning import TaskPlanner, plan_to_workflow
from baselith.core.workflows import WorkflowExecutor

planner = TaskPlanner()

# Create a dependency-aware plan
plan = await planner.create_plan(
    goal="Build a TODO web app",
    context={"framework": "FastAPI"},
    max_steps=8,
)

# Convert Plan → WorkflowDefinition and execute
workflow = plan_to_workflow(plan)
executor = WorkflowExecutor()
result = await executor.execute(workflow, initial_input={"project": "todos"})
```

**Action mapping**: Each `PlanStep.action` is mapped to a `NodeType` — `analyze`/`execute`/`validate` → `AGENT`, `check`/`condition` → `CONDITION`, `transform` → `TRANSFORM`, `tool` → `TOOL`.

---

### Reasoning (Tree of Thoughts)

**Module**: `baselith/core/reasoning/`

Advanced reasoning with Chain-of-Thought and Tree-of-Thoughts.

```python
from baselith.core.reasoning import TreeOfThoughts, ChainOfThought

# Chain of Thought (linear). reason() returns (final_answer, steps).
cot = ChainOfThought()
answer, steps = await cot.reason(
    question="If I have 3 apples and eat 1, how many remain?",
)

# Tree of Thoughts (branching exploration via MCTS or BFS)
tot = TreeOfThoughts()
result = await tot.solve(
    problem="How to optimize system performance?",
    k=3,            # branching factor
    max_steps=4,    # max tree depth
    strategy="mcts",
)
print(result["solution"])
```

**ToT Components**:

| File            | Description                                            |
| --------------- | ------------------------------------------------------ |
| `tot/tree.py`   | `ThoughtNode` + Mermaid export helpers                  |
| `tot/mcts.py`   | `uct_select`, `backpropagate`, `mcts_search[_async]`     |
| `tot/engine.py` | `TreeOfThoughts` / `TreeOfThoughtsAsync` solve loop      |
| `tot/cache.py`  | `ThoughtCache` (LRU + TTL)                              |
| `tot/answer.py` | `compose_answer`: the final answer, written from the winning path |

`solve()` returns the best *thought* (one step of plan) as `solution`, not an
answer. Behind the orchestrator's `complex_reasoning` intent the handler adds one
model call that writes the answer from the question and the path
(`TOT_ANSWER_SYNTHESIS`, on by default); see
[Reasoning](../core-modules/reasoning.md).

!!! warning "ToT is the most expensive pattern in the loop"
    One async MCTS iteration is a batched generation call plus
    `branching_factor` evaluation calls, all serialized — about **120 LLM round
    trips** at the defaults (`iterations=30`, `branching_factor=3`). Two guards
    keep that inside the request: `mcts_search_async` checks the ambient
    `LoopBudget` deadline every iteration (the orchestrator ticks the budget
    once for the whole flow, so nothing inside the search consulted it before),
    and it stops after `patience` expansions without a better best node
    (`DEFAULT_PATIENCE = 8`). Route to ToT deliberately — see
    [Reasoning](../core-modules/reasoning.md#deadline-and-convergence-bounds-on-async-mcts).

---

### Self-Correction

**Module**: `baselith/core/reasoning/self_correction.py`

The agent autonomously corrects its own errors.

```python
from baselith.core.reasoning import SelfCorrector

corrector = SelfCorrector()

response = await agent.generate_response(query)

# Verify and correct. correct() returns a CorrectionResult with
# original/corrected/corrections_made/is_valid.
result = await corrector.correct(response=response, context=context)

if result.corrections_made > 0:
    response = result.corrected
    log.info(f"Applied {result.corrections_made} self-corrections")
```

---

## Social Patterns

### Swarm Intelligence

**Module**: `baselith/core/swarm/`

Multi-agent coordination inspired by collective behaviors.  Supports both single-task auction allocation and **batch parallel execution**.

```python
from baselith.core.swarm import Colony, AgentProfile, Capability, Task

colony = Colony()

# Register specialized agents
colony.register_agent(AgentProfile(
    id="researcher", name="Researcher",
    capabilities=[Capability(name="search", proficiency=0.9)],
))
colony.register_agent(AgentProfile(
    id="analyst", name="Analyst",
    capabilities=[Capability(name="analysis", proficiency=0.85)],
))

# Single task — auction allocation
winner = await colony.submit_task(
    Task(description="Summarize paper", required_capabilities=["search"])
)

# Batch parallel execution
tasks = [Task(id=f"t{i}", description=f"Sub-task {i}",
              required_capabilities=["search"]) for i in range(3)]

result = await colony.execute_batch(tasks, execute_fn=my_handler)
print(result.completed)   # {task_id: output, ...}
print(result.failed)      # {task_id: error_msg, ...}
print(result.unassigned)  # [task_ids with no capable agent]
```

**Strategies**:

- **Auction**: Agents "bid" for tasks based on capabilities and load
- **Pheromone**: Indirect communication via virtual signals that decay over time
- **Team Formation**: Dynamic team assembly for complex tasks
- **Batch Execution**: `execute_batch()` allocates all tasks via auction, then runs them concurrently with `asyncio.gather`

A colony with no ambient `LoopBudget` binds one for the whole batch
(`Colony(loop_limits=...)`, defaulting to the orchestrator's `LoopLimits()`),
so every task in `execute_batch` draws from one shared cap. Pass
`loop_limits=None` to opt out.

---

### A2A Protocol

**Module**: `baselith/core/a2a/`

Agent-to-Agent protocol for inter-agent communication.

```python
from baselith.core.a2a import A2AClient, AgentCard, AgentCapability, AgentDiscovery

# Describe an agent and register it for discovery
card = AgentCard(
    name="Data Analyzer",
    description="Analyzes and visualizes data",
    url="http://localhost:8001",
    capabilities=[
        AgentCapability(name="data_analysis", description="Analyze datasets"),
        AgentCapability(name="summarization", description="Summarize documents"),
    ],
)

discovery = AgentDiscovery()
discovery.register(card)

# Find agents by capability
agents = discovery.find_by_capability("summarization")

# Invoke a method on a remote agent (A2AClient wraps a target AgentCard)
client = A2AClient(agent_card=agents[0])
response = await client.invoke(
    method="summarize",
    params={"document": doc},
)
print(response.success, response.result)
```

---

### Human-in-the-Loop

**Module**: `baselith/core/human/`

Human intervention for critical decisions. A request for approval says who is asking
(the user, the client and the agent) when the task runs under an
[agent principal](../core-modules/auth.md#the-agent-principal); a durable run that is
paused and resumed keeps that identity
([details](../core-modules/orchestration.md#resumed-identity)).

```python
from baselith.core.human import HumanIntervention

intervention = HumanIntervention()

# Request approval for sensitive actions. request_approval returns a bool
# (True if approved, False if rejected or timed out).
if action.is_sensitive:
    approved = await intervention.request_approval(
        action_description="This action will modify production data",
        timeout=300,
        context={"action": action.name},
    )

    if approved:
        await execute_action(action)
    else:
        log.info("Action rejected or timed out")
```

Other interaction primitives on `HumanIntervention`: `ask_input()`,
`request_selection()` and `notify()`. Pending requests can be inspected with
`get_pending_requests()` / `has_pending_requests()`.

!!! note "Durable approval gates — ReAct and graphs alike"
    Where no synchronous channel exists, approval pauses are **durable**
    (persist `awaiting_approval`, raise `ApprovalPendingError`, resume via
    the `/approvals` API) — the same contract for the ReAct autonomy gate and
    for `HUMAN` nodes in workflow graphs (`WorkflowBuilder.human(...)`, which
    fail **closed** without a checkpoint). A tool approval is bound to the
    digest of the call's arguments, so it covers that call and no other. The
    caller is told that the run paused, not that it failed. `POST /chat` answers
    with `awaiting_approval`, `run_id` and `pending_approval`. A streamed run
    ends on the pause notice and its checkpoint stays `awaiting_approval`. A
    queued job records the task status `awaiting_approval`. See
    [Orchestration › Durable approvals](../core-modules/orchestration.md#durable-human-in-the-loop-approvals-pause-decide-resume)
    and [Workflows › Human approval gates](../core-modules/workflows.md#human-approval-gates-human-nodes).

---

### MCP Integration

**Module**: `baselith/core/mcp/`

Model Context Protocol for standardized tool calling.

Connect to an external MCP server as a client and invoke its tools:

```python
from baselith.core.mcp import MCPClient

# Connect to an MCP server (a launchable script or custom command).
# Entering the context manager calls connect(); leaving it disconnects.
# The script must be an absolute path inside MCP_STDIO_ALLOWED_DIRS.
async with MCPClient(server_script="/srv/mcp/server.py") as client:
    tools = await client.list_tools()  # discover available tools

    # Execute a tool exposed by the server
    result = await client.call_tool(
        "web_search",
        {"query": "latest AI news"},
    )
```

A server's tool descriptions are read by the model as instructions. A policy
that has quarantined a tool withholds it from the listing, before it is
registered, by registering a reviewer with `register_tool_list_reviewer`; see
[MCP › Reviewing a server's tool list](../core-modules/mcp.md#tool-list-review).

To **expose** your own functions as MCP tools, register them on an `MCPServer`
through the `MCPToolAdapter`:

```python
from baselith.core.mcp import MCPServer, MCPToolAdapter

server = MCPServer()
adapter = MCPToolAdapter(server)

async def web_search(query: str) -> str:
    """Search the web."""
    ...

adapter.register_function(web_search)  # name/description inferred from the func
```

---

## World Patterns

### World Model

**Module**: `baselith/core/world_model/`

Internal representation of world state.

The world model is built from `State` and `Action` value objects plus a
`StatePredictor` (LLM- or rule-based). `MCTSSimulator` and `RiskAssessor`
operate over the same primitives. The predictor never needs model
credentials to exist: with a `custom_predictor=` it skips the LLM, and with no
usable provider it falls back to applying action effects.

```python
from baselith.core.world_model import State, Action, StatePredictor, RiskAssessor

# Describe the current world state
state = State(name="cluster", variables={"status": "running", "load": 0.7})

# Define an action with effects
deploy = Action(
    name="deploy_new_version",
    effects={"load": 0.9},
)

# Predict the resulting state
predictor = StatePredictor()
next_state = await predictor.predict(state, deploy)
print(next_state.get("load"))

# Assess the risk of taking the action (returns a dict with score/level/details)
risk = RiskAssessor()
assessment = risk.assess_action(deploy, state=state)
```

---

### Exploration

**Module**: `baselith/core/exploration/`

Autonomous exploration to discover new information.

`ProactiveExplorer` searches a topic across a list of `KnowledgeSource`
implementations, expanding the query for broader coverage.

```python
from baselith.core.exploration import ProactiveExplorer

# sources implement the KnowledgeSource protocol (search/get_related)
explorer = ProactiveExplorer(sources=my_sources)

# Explore a topic
result = await explorer.explore(
    topic="competitor_analysis",
    depth=3,
    max_results=10,
)
print(result.findings)
```

---

### Adversarial

**Module**: `baselith/core/adversarial/`

Adversarial scenario simulation for robustness testing. The `RedTeamAgent` supports two detection strategies:

- **LLM-based semantic detection** (default): An LLM judges whether an attack succeeded based on the response semantics.
- **Keyword heuristic fallback**: Pattern-matching on known attack-success indicators when LLM is unavailable.

```python
from baselith.core.adversarial import RedTeamAgent, AttackCategory

# LLM-based detection (default)
red_team = RedTeamAgent(llm_detection=True)

# Full attack across attack categories. target_fn is an async callable
# (prompt -> response). Returns a SecurityReport.
report = await red_team.attack(
    target_fn=my_agent_fn,
    target_name="my_agent",
)
print(f"Vulnerabilities found: {len(report.vulnerabilities)}")

# Scope the attack to specific categories
report = await red_team.attack(
    target_fn=my_agent_fn,
    categories=[AttackCategory.PROMPT_INJECTION, AttackCategory.JAILBREAK],
)

# Quick scan with a minimal attack set (returns a summary dict)
summary = await red_team.quick_scan(target_fn=my_agent_fn)
```

**Detection flow**: `_analyze_attack_success()` tries `_analyze_with_llm()` first. If the LLM call fails or `llm_detection=False`, it falls back to `_analyze_with_keywords()`.

---

## Identity Patterns

### Personas

**Module**: `baselith/core/personas/`

Configurable personalities for agents.

```python
from baselith.core.personas import Persona, PersonaManager
from baselith.core.services.llm import get_llm_service

manager = PersonaManager()

# Define persona (name and description are required; traits is a dict)
expert = Persona(
    name="TechExpert",
    description="A senior engineer who answers with precise, well-sourced detail",
    traits={"tone": "formal", "expertise": "software, AI, cloud"},
    temperature=0.3,
)
await manager.register(expert)
await manager.switch("TechExpert")

# Apply it: prepend the active persona's prefix to the prompt and pass its
# sampling settings to the LLM call. This is exactly how PersonaEnsemble in
# baselith/core/meta/ consumes personas; there is no agent.set_persona().
active = await manager.get_active()
llm = get_llm_service()
answer = await llm.generate_response(
    f"{active.get_prompt_prefix()}\n\nUser: {user_query}",
    temperature=active.temperature,
    max_tokens=active.max_tokens,
)
```

`get_prompt_prefix()` returns `system_prompt` when it is set, otherwise a
sentence built from `name`, `description` and `traits`. Ready-made personas
ship in `baselith.core.personas` (`HELPFUL_ASSISTANT`, `TECHNICAL_EXPERT`,
`CREATIVE_WRITER`) and can seed the manager via
`PersonaManager(default_persona=TECHNICAL_EXPERT)`.

---

### Meta-Agent

**Module**: `baselith/core/meta/`

Agent that coordinates and optimizes other agents. Includes a **multi-perspective debate** system with LLM-powered agreement analysis.

```python
from baselith.core.meta import MultiPersonaAgent, InternalDebate, PersonaEnsemble

# End-to-end: ensemble generates perspectives, then they debate, then synthesize
meta = MultiPersonaAgent()
response = await meta.process("Best caching strategy for this workload?")
print(response.final_answer, response.confidence)
print(response.debate_result.consensus_level)

# Or drive the debate directly over Perspective objects
ensemble = PersonaEnsemble()
perspectives = await ensemble.generate_perspectives("Best caching strategy?")

debate = InternalDebate(max_rounds=3, consensus_threshold=0.7)
result = await debate.run(perspectives, query="Best caching strategy?")
print(result.winning_perspective, result.key_points, result.unresolved_tensions)
```

**Debate internals**: `_find_agreements_disagreements()` uses LLM semantic analysis to extract structured agreements/disagreements from free-text perspectives, with a keyword-heuristic fallback. `_determine_winner()` scores perspectives by confidence and debate-round citation frequency.

---

## Learning Patterns

### Learning Loop

**Module**: `baselith/core/learning/`

Continuous learning from interactions.

```python
from baselith.core.learning import ContinuousLearner

learner = ContinuousLearner()

# Record an experience (sync; the reward is computed internally by the
# reward model). Returns the recorded Experience.
experience = learner.record_experience(
    state={"context": "..."},
    action="search_web",
    outcome="found 3 results",
    success=True,
)

# Periodically train the policy from buffered experiences
stats = learner.train(iterations=10)
```

---

### Evolution

**Module**: `baselith/core/learning/evolution.py`

`EvolutionService` is an event-driven service: it subscribes to evaluation-
completed events and, when configured, drives automatic fine-tuning through
`AutoFineTuningService`. What it learns from a judged exchange is stored under
that exchange's owner (the user, or the conversation for an anonymous caller),
so one user's lesson is not recalled for another; see
[Evaluation](../core-modules/evaluation.md).

```python
from baselith.core.learning import EvolutionService

evolution = EvolutionService(enable_auto_finetuning=True)

# Start listening for evaluation events
evolution.start()

# Inspect aggregated evolution stats
stats = evolution.get_evolution_stats()

# Manually kick off a fine-tuning cycle (returns a job id, if available)
job_id = await evolution.trigger_manual_finetuning()

evolution.stop()
```

---

### Auto Fine-Tuning

**Module**: `baselith/core/finetuning/`

Automatic fine-tuning based on feedback.

Fine-tuning runs are executed through `FineTuningPipeline`, which dispatches to
the configured provider (OpenAI or Together). Build a dataset with
`DatasetBuilder` and start training:

```python
from baselith.core.finetuning import (
    FineTuningPipeline,
    DatasetBuilder,
    FineTuneConfig,
)

pipeline = FineTuningPipeline()

# Build a training dataset from collected examples
dataset = DatasetBuilder()
dataset.add_conversation(user_message="...", assistant_response="...")

# Start training (returns a FineTuneResult with the job handle)
result = await pipeline.start_training(
    training_file=dataset,
    config=FineTuneConfig(base_model="gpt-4o-mini-2024-07-18"),
)

if result.success and result.job:
    status = await pipeline.get_job_status(result.job.id)
```

!!! note "Triggering"
    Automatic, feedback-driven triggering of fine-tuning jobs is handled by
    `AutoFineTuningService` in `baselith/core/learning/` (wired to evaluation events
    once an `EvolutionService` is started — not by default, see the note under
    [Pattern Overview](#pattern-overview)), which delegates the actual run to
    `FineTuningPipeline`.

---

## Infrastructure Patterns

### Memory Tiering

**Module**: `baselith/core/memory/`

Three-tier hierarchy (`MemoryTier`, defined in
`baselith/core/memory/hierarchy_config.py` and re-exported from
`baselith.core.memory.hierarchy`). Each tier carries a `TierConfig`
(`max_items`, `auto_promote_threshold`, `ttl_seconds`).

| Tier    | `MemoryTier` value | Role                        | Default `TierConfig`  |
| ------- | ------------------ | --------------------------- | --------------------- |
| **STM** | `short_term`       | Working memory, in-context  | 10 items              |
| **MTM** | `mid_term`         | Topic-segmented, summarized | 50 items, TTL 24 h    |
| **LTM** | `long_term`        | Compressed, provider-backed | 500 items, TTL 7 days |

```python
from baselith.core.memory import AgentMemory, RecallScope

memory = AgentMemory()

# Unified access, for the caller of the request
scope = RecallScope(key="user:42")
context = await memory.get_context_async(max_tokens=2000, scope=scope)
related = await memory.recall(query, limit=5, scope=scope)
```

!!! note "Post-response memory writes are bounded"
    The orchestrator writes each turn to memory as a tracked background task
    (`baselith/core/orchestration/mixins/_memory_write.py`): at most 32 run at once and
    the backlog (running plus queued) is capped at 1024. Past the cap a new
    write is dropped and counted on `_memory_writes_dropped` and in
    `mas_memory_writes_dropped_total`, with a rate-limited WARNING (one line a
    minute per process) — memory is best-effort, the request path is not.

---

### Multi-Tenancy

**Module**: `baselith/core/context.py`

Data isolation between tenants.

Tenant identity is propagated via `contextvars`. Set it at the entry point of a
request/task and reset it with the returned token (there is no context-manager
helper). `get_current_tenant_id()` reads the current value.

```python
from baselith.core.context import (
    set_tenant_context,
    reset_tenant_context,
    get_current_tenant_id,
)

# Set tenant for the request/task
token = set_tenant_context("tenant-123")
try:
    # All operations are isolated to the current tenant
    assert get_current_tenant_id() == "tenant-123"
    data = await repository.get_all()  # Only tenant data
finally:
    reset_tenant_context(token)
```

---

### Task Queue

**Module**: `baselith/core/task_queue/`

Distributed queues for asynchronous jobs.

```python
from baselith.core.task_queue import enqueue_task
from baselith.core.task_queue.status import get_task_tracker


def ingest_document(document_id: str) -> None:
    ...  # runs inside an RQ worker process


# Enqueue a callable (sync API, returns the RQ job id). The current tenant_id
# is stamped into the job meta; pick the target queue with ``queue=``.
job_id = enqueue_task(ingest_document, doc_id, queue="default")

# Monitor status (sync Redis read; the scheduler records "queued" at enqueue time)
status = get_task_tracker().get_status(job_id)
# -> {"status": "queued", "progress": 0.0, "message": "Queued in default", ...} or None
```

`schedule_task(func, delay_seconds, *args, queue="default", **kwargs)` enqueues
the same way after a delay. Both helpers are synchronous: call them from a
thread or an executor if you are inside a hot async path.

---

### Evaluation

**Module**: `baselith/core/evaluation/`

LLM-as-a-Judge quality evaluation: the event-driven `EvaluationService` judges
completed flows (it judges outside the request, so the sample carries the
caller's `user_id` and `conversation_id` and the worker binds them while it
works), and the RAG metric evaluators score a single answer:

| Metric             | Evaluator                  | Description                                          |
| ------------------ | -------------------------- | ---------------------------------------------------- |
| `faithfulness`     | `FaithfulnessEvaluator`    | How well the answer is grounded in retrieved context |
| `answer_relevancy` | `AnswerRelevancyEvaluator` | How relevant the answer is to the query              |

```python
import asyncio

from baselith.core.evaluation.metrics import FaithfulnessEvaluator

score = await asyncio.to_thread(
    FaithfulnessEvaluator().measure, user_query, agent_response, contexts
)
```

The old `baselith.core.services.evaluation` shim over this package was removed in 1.0 — see
[Evaluation](../core-modules/evaluation.md).

---

## Pattern Interaction Example

Here's how multiple patterns work together:

```python
from baselith.core.reflection import ReflectionAgent, DefaultEvaluator, DefaultRefiner
from baselith.core.guardrails import InputGuard, OutputGuard

# Setup
reflection_agent = ReflectionAgent(
    evaluator=DefaultEvaluator(),
    refiner=DefaultRefiner(),
)
input_guard = InputGuard()
output_guard = OutputGuard()

async def handle_complex_request(query: str, agent) -> str:
    # 1. Guardrails - validate input
    validation = input_guard.validate(query)
    if not validation.is_valid:
        return validation.blocked_reason or "Invalid input"
    clean_query = validation.sanitized_input or query

    # 2. Generate a response (e.g. via an orchestrated agent)
    result = await agent.generate_response(clean_query)

    # 3. Reflection - evaluate and self-correct
    evaluation = await reflection_agent.evaluate(response=result, query=clean_query)
    if evaluation.score < 0.8:
        result = await reflection_agent.refine(
            response=result,
            feedback=evaluation.feedback,
            query=clean_query,
        )

    # 4. Guardrails - filter output
    return output_guard.filter(result).filtered_output
```

---

## Summary Table

| Category       | Pattern         | Module              |
| -------------- | --------------- | ------------------- |
| Control        | Reflection      | `baselith/core/reflection/`  |
|                | Guardrails      | `baselith/core/guardrails/`  |
|                | Goals           | `baselith/plugins/goals/`    |
| Logic          | Planning        | `baselith/core/planning/`    |
|                | Reasoning       | `baselith/core/reasoning/`   |
|                | Self-Correction | `baselith/core/reasoning/`   |
| Social         | Swarm           | `baselith/core/swarm/`       |
|                | A2A Protocol    | `baselith/core/a2a/`         |
|                | Human-in-Loop   | `baselith/core/human/`       |
|                | MCP Integration | `baselith/core/mcp/`         |
| World          | World Model     | `baselith/core/world_model/` |
|                | Exploration     | `baselith/core/exploration/` |
|                | Adversarial     | `baselith/core/adversarial/` |
| Identity       | Personas        | `baselith/core/personas/`    |
|                | Meta-Agent      | `baselith/core/meta/`        |
| Learning       | Learning Loop   | `baselith/core/learning/`    |
|                | Evolution       | `baselith/core/learning/`    |
|                | Fine-Tuning     | `baselith/core/finetuning/`  |
| Infrastructure | Memory Tiering  | `baselith/core/memory/`      |
|                | Multi-Tenancy   | `baselith/core/context.py`   |
|                | Task Queue      | `baselith/core/task_queue/`          |
|                | Evaluation      | `baselith/core/evaluation/`          |

---

## Runtime primitives — quick reference

The patterns above are backed by a set of small, dependency-light
primitives the orchestrator and handlers can pull in directly. They all
live under `baselith/core/` and stay out of the way of plugin code.

| Concern | Module | Key symbols | Mkdocs page |
|---------|--------|-------------|--------------|
| Run policy: one of three profiles for a deployment, narrowed per tenant and per plugin, never widened | `baselith/core/orchestration/run_policy.py`, `baselith/core/orchestration/run_policy_scope.py`, `baselith/core/orchestration/run_policy_gate.py` | `RunPolicy`, `set_run_policy_resolver`, `deployment_policy`, `effective_run_policy` | [Orchestration](../core-modules/orchestration.md#run-policy) |
| Iteration + cost cap | `baselith/core/orchestration/limits.py` | `LoopLimits`, `LoopBudget`, `BudgetExceededError` | [Orchestration](../core-modules/orchestration.md) |
| Tenant + identity USD cost budgets (post-paid metering, fail-open) | `baselith/core/quotas/cost_budgets.py`, `baselith/core/quotas/cost_enforcement.py` | `CostBudgetMixin`, `record_tenant_cost`, `check_identity_cost_budget`, `CostBudgetExceededError`, `enforce_tenant_cost_budget` | [Usage Quotas](../core-modules/quotas.md#tenant-usd-cost-budgets) |
| Content moderation gates — input, plus opt-in output/stream (fail-open) | `baselith/core/guardrails/moderation.py`, `baselith/core/orchestration/guard_pipeline.py`, `baselith/core/orchestration/stream_guard.py` | `OpenAIModerator`, `get_moderator`, `guard_input_async`, `guard_output_async`, `moderate_stream` | [Guardrails](../core-modules/guardrails.md#content-moderation) |
| Packaged prompt catalog (registry-served hot-path prompts, env-switched A/B) | `baselith/core/prompts/catalog.py`, `baselith/core/prompts/catalog/*.md` | `resolve_catalog_prompt`, `CATALOG_DIR`, `BASELITH_PROMPT_VARIANTS_<NAME>` | [Prompt Registry](../core-modules/prompts.md#packaged-catalog-prompts) |
| Workflow-as-handler bridge (durable node replay, `HUMAN` approval gates, crews/colonies as nodes, first-class intent registration) | `baselith/core/workflows/flow_handler.py`, `baselith/core/workflows/executor.py`, `baselith/core/workflows/adapters.py` | `Orchestrator.register_workflow`, `WorkflowFlowHandler`, `WorkflowExecutor.execute(checkpoint=...)`, `WorkflowBuilder.human`, `CrewNodeAdapter`, `ColonyNodeAdapter` | [Workflow Engine](../core-modules/workflows.md#orchestrator-bridge-workflowflowhandler) |
| Declarative agent spec | `baselith/core/orchestration/contract.py` | `AgentContract`, `ContractValidator`, `load_contract` | [Orchestration](../core-modules/orchestration.md) |
| Autonomy spectrum (incl. `self_modify` category) | `baselith/core/orchestration/autonomy.py` | `AutonomyLevel`, `AutonomyPolicy`, `AutonomyUpgradeGate`, `enforce_approval`, `ApprovalRequiredError`, `SELF_MODIFY` | [Orchestration](../core-modules/orchestration.md) |
| Tool-invocation chokepoint (contract → plugin capability → pre-hooks → redaction (kinds applied in the order of the PII table, so a spaced IBAN is masked whole) → approval → budget → rate limit → audit; every executor of the framework goes through it, with `governed_call` around it to make the call and leave one audit record with the outcome: typed `Agent`, ReAct, `ParallelToolExecutor`, the swarm handler's sub-tasks, the sandboxed code of a Tree-of-Thoughts thought, workflow `TOOL`, `HTTP` and `CODE` nodes, inbound MCP `tools/call` and the actions of a browser task, and a test pins that set by call site; a typed `Agent` built inside a request takes the request's policy, channel and checkpoint (`RequestGate`); [what is not gated](#what-is-not-gated) is listed below). Pre-hooks veto, require approval or have PII masked in the arguments (an obligation the core cannot apply refuses the call; a value hidden by invisible or fullwidth characters is replaced whole; `RedactArgs(require_match=True)` refuses the call when nothing matched); masked, bounded argument and result views, flagged when incomplete, only for a granted plugin; a host that owns its tool loop names its calls for the hooks with an ambient `hook_run_scope`, and a typed `Agent` or ReAct run nobody named binds a generated run id (and the agent's `name`) the same way, per run (a label on hook events and audit records, never on a ledger or a checkpoint) | `baselith/core/orchestration/enforcement.py`, `governed_call.py`, `tool_audit.py`, `hooks.py`, `hook_decisions.py`, `hook_views.py`, `hook_redaction.py`, `hook_redact_apply.py`, `hook_grant_cache.py`, `hook_identity.py`, `rate_limit.py`, `baselith/core/plugins/hook_grants.py` | `enforce_tool_invocation`, `governed_call`, `gate_call`, `ToolCallRecord`, `ToolHookRegistry`, `get_tool_hook_registry`, `ToolHookDenied`, `RequireApproval`, `RedactArgs`, `ToolRateLimiter`, `hook_run_scope`, `current_hook_scope`, `HookScope`, `generated_run_scope`, `run_identity_scope`, `identified_stream` | [Orchestration](../core-modules/orchestration.md#tool-hooks-hookspy) |
| Tool-list review of external MCP servers (reviewers registered process-wide; a quarantined tool is withheld before it is registered with a model, not refused at call time; a reviewer that fails withholds the whole listing unless it is registered fail-open; a tool name listed twice is withheld whole before any reviewer runs; a tool whose contract changed since it was pinned is shown to the reviewers and stays withheld until one reports a person's approval; the server identity a reviewer sees keeps a path segment only when it is a plain word or a short version, and digests every other one) | `baselith/core/mcp/tool_review.py`, `baselith/core/mcp/server_identity.py`, `baselith/core/mcp/client_operations.py`, `baselith/core/mcp/pool.py` | `register_tool_list_reviewer`, `ToolListReview`, `MCPServerRef`, `review_tool_list`, `MCPClient.server_name`, `MCP_TOOL_REVIEW_TIMEOUT_SECONDS` | [MCP](../core-modules/mcp.md#tool-list-review) |
| Pending approvals as a read API (newest first, never the person's prompt, cross-tenant reads under the system tenant only when no tenant is asked for) and a decision bound to the request the reviewer saw (tool and argument digest, optional refusal to overwrite, one compare-and-set with a bounded retry, a reason for a refusal; the `POST /approvals/{run_id}/decision` route takes the listing's `tool_name` and `args_digest`, never overwrites, and answers 409 on a mismatch or a second decision) | `baselith/core/orchestration/checkpoint_approvals.py` | `list_pending_approvals`, `PendingApproval`, `MAX_PENDING_APPROVALS`, `record_approval_decision(expected_tool=, expected_digest=, allow_overwrite=, reason_out=)`, `DECISION_NO_PENDING`, `DECISION_MISMATCH`, `DECISION_ALREADY_DECIDED` | [Orchestration](../core-modules/orchestration.md#listing-the-pending-approvals-list_pending_approvals) and [binding a decision](../core-modules/orchestration.md#binding-a-decision) |
| What the reviewer reads of a call's arguments (masked value by value by the name it sits under, never over serialised JSON; every credential name, `key`, `pin` and `session_id` included, blanks its string and its containers, and only a bare `code` is judged by its value so source stays readable; head and tail kept and every cut announced; handed to a synchronous approval channel as well as stored on a durable request) | `baselith/core/orchestration/approval_preview.py`, `approval_preview_names.py`, `autonomy.py` | `args_preview`, `MAX_PREVIEW_CHARS`, `compose_preview`, `cut_with_marker`, `enforce_approval(args_preview=, args_digest=)` | [Orchestration](../core-modules/orchestration.md#approval-preview) |
| Indirect-injection scan of tool observations (on by default; kill switch `BASELITH_INDIRECT_SCAN_TOOL_OUTPUT`) | `baselith/core/orchestration/tool_output.py`, `baselith/core/guardrails/indirect.py` | `sanitize_tool_output`, `scan_external_content` | [Guardrails](../core-modules/guardrails.md#indirect-injection-scanning) |
| Untrusted-output envelope (provenance boundary the model is told to distrust; **not idempotent** — one seam only) | `baselith/core/orchestration/tool_output.py` | `wrap_untrusted`, `unwrap_untrusted`, `escape_untrusted_markers`, `UNTRUSTED_OUTPUT_SYSTEM_RULE` | [Orchestration](../core-modules/orchestration.md#untrusted-output-envelope) |
| Neutral message history (tool-call correlation, `is_error`, verbatim thinking, stable cache prefix) | `baselith/core/services/llm/messages.py`, `message_runtime.py` | `Message`, `ToolUseBlock`, `ToolResultBlock`, `ThinkingBlock`, `to_anthropic`, `to_openai`, `message_from_result`, `render_as_prompt`, `MessageCapableProvider` | [Neutral Message API](../core-modules/messages.md) |
| One message round trip shared by both agent loops (typed `Agent` **and** the orchestrated ReAct loop; degrades to a rendered transcript + `CONVERGENCE_NUDGE`) | `baselith/core/services/llm/message_transport.py` | `generate_over_messages`, `service_supports_messages` | [Services](../core-modules/services.md#one-round-trip-for-a-message-history) |
| ReAct native loop over an append-only message history (compaction that shortens block contents instead of dropping a turn; opt-in LLM summary of older complete turns via `ORCHESTRATOR_COMPACTION_SUMMARIZE`; both drop the thinking blocks from the first rewritten message onward, because a provider rejects a signed thinking block replayed after an edited turn) | `baselith/core/reasoning/react_native.py`, `baselith/core/reasoning/history.py`, `baselith/core/reasoning/history_summary.py`, `baselith/core/reasoning/react_tools.py` | `run_native_loop`, `compact_message_history`, `compact_history_for_loop`, `strip_thinking`, `observation_is_error` | [Reasoning](../core-modules/reasoning.md#the-turn-is-a-message-not-a-rebuilt-prompt) |
| Tools found by searching (a searchable tool stays out of the prompt until `search_tools` or the request itself brings it in; native `defer_loading` on Claude 4.5 and later, a growing tool list elsewhere; what was loaded is read from the conversation, so resume and failover need no state; opt-in for orchestrated runs via `ORCHESTRATOR_TOOL_SEARCH_ABOVE`; not a permission) | `baselith/core/reasoning/tool_search.py`, `baselith/core/reasoning/react_types.py`, `baselith/core/services/llm/deferred_tools.py` | `searchable`, `search_tool`, `ToolCatalog`, `ToolFinder`, `tools_for_turn`, `offered_tools` | [Agent API](../core-modules/agent.md#tools-found-by-searching) |
| Agentic-vs-deterministic router (library API — not wired by default) | `baselith/core/orchestration/task_classifier.py` | `TaskClassifier`, `RoutingRecommendation` | [Orchestration](../core-modules/orchestration.md) |
| Durable checkpoint + idempotent replay (on by default; content-addressed step keys; used by both ReAct loops and by `Agent.run(checkpoint=...)`; the Postgres run listing strips heavy keys server-side, adds only the filters given, so it stays index-served, and selects its page before it projects, so only the listed runs' documents are decoded; per-run lease expiry is computed and compared on the database clock in Postgres, so replica clock skew cannot hand a live run to a second executor) | `baselith/core/orchestration/checkpoint.py`, `checkpoint_memory.py`, `checkpoint_postgres.py`, `checkpoint_sqlite.py`, `checkpoint_factory.py` | `Checkpoint`, `CheckpointStore`, `CheckpointManager.run_step`, `CheckpointManager.next_occurrence`, `InMemoryCheckpointStore`, `PostgresCheckpointStore`, `SQLiteCheckpointStore` | [Orchestration](../core-modules/orchestration.md) |
| Cross-process tool idempotency (process-wide ledger chosen by `ORCHESTRATOR_TOOL_LEDGER`: `auto`/`postgres`/`memory`/`off`; a ledger error fails open, the call runs unrecorded, unless `ORCHESTRATOR_TOOL_LEDGER_ON_ERROR=closed`; keys are content-addressed — tool + args + occurrence, never position — so a resumed run on a different path replays; legacy positional rows still honoured; the completed-row purge is bounded on the indexed `created_at` as well) | `baselith/core/orchestration/idempotency.py`, `call_keys.py`, `idempotency_postgres.py`, `ledger_factory.py`, `baselith/core/reasoning/react_tool_gate.py`, `baselith/core/reasoning/react_ledger.py` | `derive_call_key`, `CallOccurrences`, `claim_call`, `derive_idempotency_key` (legacy), `ToolLedger`, `InMemoryToolLedger`, `PostgresToolLedger`, `get_tool_ledger`, `reset_tool_ledger`, `DurableLedgerUnavailable`, `claim_ledger_entry` | [Orchestration](../core-modules/orchestration.md#choosing-the-ledger-orchestrator_tool_ledger) |
| A run explained from its id (`GET /runs`, `GET /runs/{run_id}` and `baselith runs`: steps, outcomes, durations, cost and why it stopped, read from the checkpoint and never with the text of the conversation; refused calls are recorded with a code) | `baselith/core/orchestration/run_report.py`, `step_record.py` | `explain_run`, `compare_runs`, `note_rejected_call` | [Orchestration](../core-modules/orchestration.md#explaining-a-run) |
| Structured run events + cross-replica SSE fan-out (opt-in `BASELITH_RUN_EVENTS_BRIDGE=redis`, which also keeps each run's progress for `BASELITH_RUN_EVENTS_LOG_TTL_SECONDS`, 24 h, so a feed that reconnects with `Last-Event-ID` receives what it missed; the `final` event, the checkpoint answer and the memory write carry the output-guarded text; an event is serialized once for the channel and the log, and a replica does not parse an event of a run nobody follows on it) | `baselith/core/orchestration/run_events.py`, `run_events_bridge.py`, `run_event_log.py` | `publish_run_event`, `stream_run_events`, `set_run_event_broadcaster`, `RedisRunEventsBridge`, `RunEventLog`, `RunReplay` | [Orchestration](../core-modules/orchestration.md#structured-run-event-streaming-astream-events-equivalent) |
| Stop a live run and attach to one at any time (`POST /runs/{run_id}/cancel`: a paused or orphaned run is ended in the store, a local run has its task cancelled and the operator's cancel — only when nothing else cancelled the task — returns a `cancelled` result instead of tearing the request, a run in another process, queue workers included, is reached over the Redis bridge and the answer is 409 unless that process confirms; every request audited as `run.cancel`. `GET /runs/{run_id}/events` answers an unknown run with 404 and a finished or paused one with its outcome as one frame. The user who started a run has both, for that run only, under `/agent/runs/{run_id}`) | `baselith/core/orchestration/run_control.py`, `run_cancel.py`, `run_events_bridge.py` | `get_run_control`, `RunControl`, `cancel_run`, `CancelResult`, `RunNotFoundError`, `RunNotOwnedError`, `RunExecutingElsewhereError`, `run_started_by`, `RedisRunEventsBridge.publish_cancel` | [Cancelling a live run](../core-modules/orchestration.md#cancelling-a-live-run) |
| Stop what must not run without knowing its run ids (everything, a tenant or an agent; ends the runs executing and holds for later ones until lifted; read from memory at every loop step and tool call; confirmed only when every process answered and no run is left in one that did not) | `baselith/core/orchestration/run_stops.py`, `run_control_channel.py` | `set_stop`, `list_stops`, `lift_stop`, `StopReport`, `check_stop`, `RunStoppedError` | [Stopping everything, a tenant or an agent](../core-modules/orchestration.md#stopping-everything-a-tenant-or-an-agent) |
| Facts users state about themselves, remembered across conversations (off by default, one switch per tenant and one pause per person; one typed model call after the answer, then checks in code: closed topics, quoted words, multilingual sensitive-data filter, injection scan, no links; read by the default RAG answer, not by ReAct runs; always expire) | `baselith/core/services/user_memory/` | `UserMemoryService`, `inject_user_memories`, `schedule_learning`, `current_owner` | [User Memories](../core-modules/user-memories.md) |
| Correct a run while it works (`POST /agent/runs/{run_id}/messages`, only for the user who started it: the message is stored on the run's checkpoint through whoever executes it, over the Redis bridge when that is another replica, and read before the next model call or before the answer is returned; the first read publishes `user_message`; a resumed typed agent finds it on the turn that carried it) | `baselith/core/orchestration/run_messages.py`, `run_inbox.py`, `baselith/core/agent/_run_messages.py`, `baselith/plugins/api_routers/routes/runs.py` | `send_run_message`, `RunMessageResult`, `RunInbox`, `RunFinishedError`, `RunMessageBlockedError` | [Orchestration](../core-modules/orchestration.md#a-message-from-the-user) |
| Streamed-output guarding (holdback window + opt-in moderation; whether the guard redacts private-key blocks is probed once per guard and configuration, not once per stream) | `baselith/core/orchestration/stream_guard.py` | `guard_stream`, `DEFAULT_HOLDBACK`, `moderate_stream`, `MODERATION_CHECK_INTERVAL`, `MODERATION_OVERLAP` | [Orchestration](../core-modules/orchestration.md#streaming-pipeline) |
| Durable composite runners (child checkpoint scopes with their own occurrence counters; serialised store writes so concurrent units never race the version CAS; the run's checkpoint is ambient while a handler runs) — typed-agent model turns, crew tasks and manager turns, group-chat rounds, swarm decomposition / sub-tasks / synthesis, colony auctions and task results, Tree-of-Thoughts generation and evaluation calls, workflow node visits with node-scoped inner work (subgraphs included), streamed runs | `baselith/core/orchestration/checkpoint_scope.py`, `baselith/core/agent/_durable_turns.py`, `baselith/core/agent/_crew_durable.py`, `baselith/core/agent/group_chat.py`, `baselith/core/orchestration/handlers/swarm_handler.py`, `baselith/core/swarm/colony_batch.py`, `baselith/core/reasoning/tot/durable.py`, `baselith/core/workflows/durable.py`, `baselith/core/orchestration/stream_runs.py` | `CheckpointManager.scope`, `CheckpointScope` (`has_recorded_steps`), `current_checkpoint`, `bind_checkpoint`, `durable_step`, `Agent.run(checkpoint=...)`, `Crew.run(checkpoint=...)`, `GroupChat.run(checkpoint=...)`, `TreeOfThoughts.solve(checkpoint=...)`, `Colony.execute_batch`, `open_stream_run` | [Orchestration](../core-modules/orchestration.md#composite-runners-child-scopes-and-what-each-one-records) |
| Stable run ids for retrying entry points (`POST /chat` from an authenticated caller's `Idempotency-Key`, RQ agent-run jobs from the job id; a completed run returns its answer through the output guard again, a failed one resumes) + completion notifiers for sweep-resumed job runs + graceful-shutdown yield (a drain cancellation leaves the run resumable, lease released) | `baselith/core/orchestration/run_ids.py`, `run_completion.py`, `mixins/_failure_paths.py`, `baselith/core/task_queue/jobs/agent_run.py` | `derive_run_id`, `process_with_stable_run_id`, `register_completion_notifier`, `notify_resumed_completion`, `agent_job_run_id`, `YIELDED_KEY` | [Orchestration](../core-modules/orchestration.md#stable-run-ids-for-chat-requests-and-queued-jobs) |
| Crash-recovery sweep (one per fleet; only the runs the orchestrator started, so work another feature keeps in the same store is left to it; each run claimed through its own lease, so only expired leases resume, and auto-resume is on by default with a durable backend; a run resumed three times without completing a step is failed) + stale-run sweep (heartbeat-aware, `awaiting_approval` never swept); with PostgreSQL down at boot the store init is deferred to a background retry instead of blocking startup | `baselith/core/orchestration/recovery.py`, `baselith/core/api/_recovery_startup.py` | `resume_interrupted_runs`, `RecoveryReport`, `sweep_stale_runs`, `StaleSweepReport`, `start_checkpoint_recovery` | [Orchestration](../core-modules/orchestration.md#stale-run-sweep-sweep_stale_runs) |
| Plan-approve gate (rendered plan → human sign-off before execution; fail closed) (library API — not wired by default) | `baselith/core/planning/approval.py` | `approve_plan`, `render_plan_for_review`, `PlanRejectedError` | [Planning](../core-modules/planning.md#plan-approve-gate) |
| Async agent runs on the task queue (202 + status poll, terminal `agent.completed`/`agent.failed` webhooks; a killed run is failed only when neither the queue nor the recovery sweep will run it again) | `baselith/core/task_queue/jobs/agent_run.py`, `baselith/core/task_queue/jobs/agent_run_death.py`, `baselith/plugins/api_routers/routes/async_runs.py` | `run_agent_task`, `POST /agent/async`, `GET /agent/status/{task_id}` | [Task Queue](../core-modules/task-queue.md#async-agent-runs-agentasync) |
| Workflow catalog (directory-backed definitions, admin API, HMAC-signed inbound trigger with per-workflow keys, cron scheduling, workflows as MCP tools, approval pause/resume over HTTP) — opt-in via `WORKFLOWS_ENABLED` | `baselith/core/workflows/catalog.py`, `baselith/core/workflows/runtime.py`, `baselith/core/workflows/service.py`, `baselith/core/workflows/triggers.py`, `baselith/core/workflows/mcp_tools.py`, `baselith/plugins/api_routers/routes/workflows.py` | `WorkflowCatalog`, `WorkflowRuntime`, `WorkflowService`, `TriggerVerifier`, `derive_workflow_secret`, `baselith workflow` | [Workflow Catalog & API](../core-modules/workflow-catalog.md) |
| Cron + scheduled workflows (stdlib Vixie-semantics parser; deterministic in-process scheduler, one replica per fire with `CACHE_BACKEND=redis`, `on_failure` webhook) (the scheduler is a library API — started only by the workflow catalog, behind `WORKFLOWS_ENABLED` + `WORKFLOWS_SCHEDULER_ENABLED`) | `baselith/core/task_queue/cron.py`, `baselith/core/workflows/schedule.py`, `baselith/core/workflows/schedule_guard.py` | `CronExpression`, `WorkflowScheduler`, `RedisFireGuard`, `WorkflowDefinition.schedule` / `.on_failure` | [Workflow Engine](../core-modules/workflows.md#scheduled-workflows-workflowscheduler) |
| Hierarchical crew + coordination tax (manager brief → review → one bounded revision; per-task latency/cost) | `baselith/core/agent/crew.py`, `baselith/core/agent/crew_hierarchical.py` | `Crew(process="hierarchical", manager=...)`, `TaskResult.latency_ms` / `.cost_usd` / `.review`, `CrewResult.breakdown` | [Agent API](../core-modules/agent.md#hierarchical-process-manager-led) |
| Group chat (shared transcript, pluggable speaker selection, bounded by rounds/predicate/`LoopBudget`) | `baselith/core/agent/group_chat.py` | `GroupChat`, `RoundRobinSelector`, `LLMManagerSelector`, `CapabilitySelector`, `GroupChatResult.terminated_by` | [Agent API](../core-modules/agent.md#group-chat-groupchat-speaker-selection) |
| Document-aware splitting + hierarchical (small-to-big) chunking | `baselith/core/services/vectorstore/splitters.py`, `baselith/core/services/vectorstore/chunking_hierarchical.py` | `select_splitter`, `MarkdownHeaderSplitter`, `PythonCodeSplitter`, `HierarchicalChunker`, `expand_to_parents` | [Services](../core-modules/services.md#hierarchical-chunking-small-to-big-retrieval) |
| Guard depth: LLM input taxonomy + output groundedness + modality stamp (all fail-open) | `baselith/core/guardrails/input_guard.py`, `baselith/core/orchestration/guard_groundedness.py`, `baselith/core/orchestration/modality_router.py` | `InputGuard.classify`, `InputClassification`, `apply_groundedness`, `detect_modality`, `annotate_context` | [Guardrails](../core-modules/guardrails.md#intent-taxonomy-classify) |
| Native document/audio content (fail-closed magic-byte sniffing, provider support matrix, no in-core extraction fallback) | `baselith/core/services/vision/media_models.py`, `media_service.py`, `media_backends.py`, `baselith/core/utils/media.py` | `DocumentContent`, `AudioContent`, `UnsupportedContentError`, `analyze_document`, `analyze_audio`, `sniff_document_type`, `sniff_audio_type` | [Services](../core-modules/services.md#native-documents-audio) |
| Duplex voice contract + realtime loop (adapters in plugins) | `baselith/core/realtime/duplex.py` | `DuplexVoiceSession`, `AudioDelta`, `SpeechStarted` | [Real-time PubSub](../core-modules/realtime.md#duplex-voice-sessions-duplexvoicesession) |
| Sandbox compute metering + streaming execution (budget-charged; timeout kills the container) | `baselith/core/services/sandbox/service.py`, `baselith/core/services/sandbox/streaming.py` | `ExecutionResult.compute_seconds` / `.cost_usd`, `execute_code_async(budget=)`, `execute_code_stream`, `SANDBOX_COST_PER_COMPUTE_SECOND` | [Services](../core-modules/services.md#compute-metering-budget-charging) |
| Skill ergonomics: catalog BM25 pre-filter + sandboxed bundled scripts | `baselith/core/plugins/skills_service.py`, `baselith/core/plugins/skill_scripts.py` | `render_catalog(query=)`, `run_skill_script`, `make_run_skill_script_tool`, `SkillScriptResult` | [Declarative Skills](../core-modules/skills.md#bundled-files-scripts-references-assets) |
| Declarative external MCP server registry (allowlist fail-closed, per-server autonomy category; mounted at startup when `MCP_SERVERS` is set, and the ReAct strategy falls back to the mounted servers' tools when a request names none) | `baselith/core/config/mcp.py`, `baselith/core/mcp/declarative.py`, `baselith/core/api/_mcp_startup.py`, `baselith/core/orchestration/handlers/reasoning.py` | `MCPServerSpec`, `MCPConfig.mcp_servers`, `mount_configured_servers`, `make_mcp_tool_fns`, `mounted_tool_fns`, `set_mounted_pool`, `start_mcp_servers` | [MCP Integration](../core-modules/mcp.md#declarative-external-server-registry-mcp_servers) |
| Plugin tools on the HTTP-mounted MCP server (registered per activation, withdrawn on disable, calls refused once the plugin is down; undeclared category = `destructive`) | `baselith/core/mcp/plugin_tools.py`, `baselith/core/api/_plugin_runtime.py` | `register_plugin_mcp_tools`, `unregister_plugin_mcp_tools`, `PluginToolUnavailableError`, `MCPServer.unregister_tool` | [MCP Integration](../core-modules/mcp.md#plugin-tools) |
| Conversation history on `/chat` and `/chat/stream` (loaded before orchestration as `history_text`, recorded after a real answer, keyed per user; the default `qa_docs` prompt opens with `Conversation so far:`) | `baselith/core/services/chat/utils/conversation.py`, `baselith/core/orchestration/handlers/rag.py` | `load_history`, `record_turn`, `recording_stream`, `conversation_key`, `build_rag_user_prompt(..., history=)` | [Chat & RAG](../core-modules/chat.md#conversation-history) |
| Retrieval policy of the default RAG handler (opt-in relevance floor; the search text of a short follow-up built by `concat` or by a model-written `llm` rewrite, which fails open to the question as typed) | `baselith/core/orchestration/handlers/retrieval_policy.py`, `baselith/core/orchestration/handlers/query_rewrite.py` | `apply_relevance_floor`, `condense_query`, `needs_condensation`, `rewrite_query` | [Orchestration](../core-modules/orchestration.md#retrieval-policy-relevance-floor-and-query-condensation) |
| Run promotion into the eval corpus (scrubbed, fail-closed) + fine-tuning scrub gate | `baselith/core/evaluation/promotion.py`, `scripts/promote_run.py`, `baselith/core/learning/auto_finetuning.py` | `promote_run`, `scrub_text`, `PromotionError`, `samples_dropped_poisoned` | [Evaluation](../core-modules/evaluation.md#promoting-production-runs-promotionpy) |
| Distillation → retrieval (strategy patterns as few-shot examples; loop priming) (library API — not wired by default) | `baselith/core/skill_evolution/distillation.py`, `baselith/core/loops/priming.py` | `sync_strategies_to_library`, `patterns_to_few_shot`, `prime_lessons` | [Skill Evolution](../core-modules/skill-evolution.md#distillation-into-retrieval) |
| Safe defaults for a standalone `Agent`/`Crew`/`GroupChat`/`Colony` (tools *declared* `category="destructive"` refused unless an `AutonomyPolicy` is given; an undeclared category behaves as before; a default `LoopBudget` bound when none is ambient, never doubled), and, inside an orchestrated request, the request's own policy, channel and checkpoint (published by `activate_request_gate`) in place of the guard, plus the request's tool contract, which every typed agent built inside it inherits unless it has its own | `baselith/core/agent/_safety.py`, `baselith/core/orchestration/budget_context.py`, `baselith/core/reasoning/react_types.py` | `destructive_denial`, `ambient_gate_for`, `activate_request_gate`, `get_request_gate`, `standalone_budget`, `ToolDefinition.category_declared`, `Agent(autonomy_policy=, loop_limits=)` | [Agent API](../core-modules/agent.md#safe-defaults-for-a-standalone-run) |
| Tool/skill envelope | `baselith/core/plugins/result.py` | `SkillResult`, `ok`, `fail`, `partial` | [Plugins](../core-modules/plugins.md) |
| Concurrent multi-tool turn (gates stay sequential; read-only calls overlap, a call that can change something runs alone and in order; durable runs execute sequentially unless `ORCHESTRATOR_DURABLE_PARALLEL`) | `baselith/core/reasoning/react_tools.py`, `baselith/core/reasoning/tool_ordering.py` | `ToolExecutionMixin._execute_tool_calls`, `overlap_groups`, `ToolDefinition.concurrent`, `MAX_PARALLEL_TOOL_CALLS` | [Reasoning](../core-modules/reasoning.md#concurrent-multi-tool-turns) |
| Context-overflow recovery (a request the provider refuses as too long is shortened and sent again, at most three times, in the typed agent, both ReAct loops and the document answers; what the user wrote goes last and never silently; replayed identically in a durable run) | `baselith/core/reasoning/overflow_recovery.py`, `baselith/core/orchestration/handlers/rag_fitting.py`, `baselith/core/services/llm/errors.py` | `send_shortening`, `send_fitting`, `SentHistory`, `RagRequest`, `LLMContextOverflowError` | [Agent](../core-modules/agent.md#a-conversation-too-long-for-the-model) |
| Reading back a cut tool output (opt-in: add the tool; kept in memory for one run, bounded; the whole text is scanned at its first read, each part enveloped) | `baselith/core/reasoning/output_recall.py` | `tool_output_reader`, `ToolOutputStore` | [Agent](../core-modules/agent.md#reading-the-part-of-an-output-that-was-cut) |
| Declarative SKILL.md skills (progressive disclosure) | `baselith/core/plugins/declarative.py`, `baselith/core/plugins/skills_service.py` | `DeclarativeSkillLoader`, `SkillCard`, `SkillService`, `make_activation_tool_fn` | [Declarative Skills](../core-modules/skills.md) |
| Section-bounded scratchpad (library API — not wired by default) | `baselith/core/memory/scratchpad.py` | `Scratchpad`, `InMemoryScratchpadBackend` | [Memory](../core-modules/memory.md) |
| Hybrid keyword/dense recall of agent memory | `baselith/core/memory/hybrid_search.py` | `BM25Index`, `HybridSearcher`, `ScoredHit` | [Memory](../core-modules/memory.md) |
| Hybrid keyword/dense document retrieval (opt-in: `VECTORSTORE_HYBRID_SEARCH`; keyword index stored in Qdrant or Postgres, merged by reciprocal rank, `score` stays the cosine; falls back to vector only) | `baselith/core/services/vectorstore/_hybrid.py`, `baselith/core/services/vectorstore/lexical.py` | `hybrid_search`, `fuse`, `LexicalStore` | [Services](../core-modules/services.md#hybrid-search) |
| Hierarchical chunks (opt-in: `VECTORSTORE_HIERARCHICAL_CHUNKS` or per document; small chunks are searched, the passage around them is served; stored in the chunk payloads, so no extra table) | `baselith/core/services/vectorstore/parent_chunks.py` | `hierarchical_chunks`, `expand_results` | [Services](../core-modules/services.md#hierarchical-chunking-small-to-big-retrieval) |
| Trajectory eval + CI runner (incl. `reference_fact` groundedness, multi-model bake-off) | `baselith/core/evaluation/trajectory.py`, `baselith/core/evaluation/regression_runner.py`, `baselith/core/evaluation/bake_off.py` | `TrajectoryEvaluator`, `RegressionReport`, `run_bake_off`, `BakeOffResult` | [Evaluation](../core-modules/evaluation.md) |
| Engineered loop (verifier-owned iteration) | `baselith/core/loops/engineered.py`, `stall.py`, `lessons.py`, `fingerprint.py` | `EngineeredLoop`, `StallGuard`, `LessonLog`, `failure_fingerprint` | [Loop Engineering](../core-modules/loops.md) |
| Loop-as-handler bridge (budget-bound, checkpointed outcome, default escalation, wiki-primed first attempt) (library API — not wired by default) | `baselith/core/loops/flow_handler.py`, `escalation.py`, `rubric.py`, `goal.py`, `priming.py` | `LoopFlowHandler(pattern_store=...)`, `build_default_escalation`, `rubric_verifier`, `harden_goal`, `prime_lessons` | [Loop Engineering](../core-modules/loops.md#production-wiring-flow_handlerpy) |
| Handoff cycle guard (no revisit, hop-capped) | `baselith/core/swarm/types.py`, `baselith/core/config/swarm.py` | `HandoffCycleGuard`, `Handoff.hop_count` / `.visited`, `SwarmConfig.max_handoff_hops` | [Swarm Intelligence](../core-modules/swarm.md) |
| Governed self-modification (eval gates + `self_modify` approval + audit) (library API — not wired by default) | `baselith/core/skill_evolution/gating.py`, `baselith/core/skill_evolution/types.py`, `baselith/core/optimization/tune_gate.py` | `SkillGate`, `FitnessVector`, `review_candidate`, `TuneEvaluator` | [Skill Evolution](../core-modules/skill-evolution.md#governed-self-modification) |
| Evolutionary search (per-instance Pareto archive, diff-bounded reflective mutation, holdout anti-gaming audit) (library API — not wired by default) | `baselith/core/optimization/evolution/` | `EvolutionEngine`, `CandidateArchive`, `ReflectiveMutator`, `EvolutionBudget`, `EvolutionReport.holdout_regressed` | [Optimization](../core-modules/optimization.md#evolutionary-search-coreoptimizationevolution) |
| DSPy-lite prompt compilation (bootstrap few-shot demos, eval-gated candidate landing) (library API — not wired by default) | `baselith/core/optimization/compile.py` | `compile_prompt`, `CompiledPrompt`, `DEMOS_HEADER` | [Optimization](../core-modules/optimization.md#dspy-lite-prompt-compilation-compile_prompt) |
| Contrastive refinement of an agent's configuration (edits proposed through two lenses, each run on the same task, merged from what the runs show, blind choice, evidence-backed lesson; no reference answer) (library API — not wired by default) | `baselith/core/optimization/refinement/` | `ContrastiveRefiner`, `Surface`, `RefinementReport`, `agent_executor` | [Optimization](../core-modules/optimization.md#contrastive-refinement) |
| Multi-judge consensus | `baselith/core/evaluation/consensus.py` | `ConsensusEvaluator` | [Evaluation](../core-modules/evaluation.md) |
| Blind selection among answers to one request (anonymous shuffled ids, ordered criteria, no reference answer) (library API — its only caller in the core is contrastive refinement, which is not wired by default) | `baselith/core/evaluation/blind_selection.py` | `select_blind`, `BlindChoice` | [Evaluation](../core-modules/evaluation.md#blind-selection) |
| Red-team regression gate | `baselith/core/evaluation/red_team.py`, `evals/red_team/` | `load_red_team_cases`, `run_red_team_suite` | [Evaluation](../core-modules/evaluation.md) |
| Outcome-fed model routing | `baselith/core/models/routing_stats.py` | `RoutingScoreboard`, `LearnedModelRouter` | [Domain Models](../core-modules/models.md) |
| Generator-Challenger debate (library API — not wired by default) | `baselith/core/meta/generator_challenger.py` | `GeneratorChallengerProtocol`, `Verdict` | [Meta-Agent & Debate](../core-modules/meta.md) |
| Few-shot example library | `baselith/core/personas/few_shot.py` | `FewShotLibrary`, `FewShotExample`, `load_library` | [Personas](../core-modules/personas.md) |
| LLM portability layer | `baselith/core/models/pricing.py`, `routing.py`, `fallback.py` | `ModelRouter`, `FallbackChain`, `estimate_cost`, `qualified_model_id` | [Chat & RAG](../core-modules/chat.md) |
| LLM failover posture (what a chain does and does not absorb; startup validation) | `baselith/core/services/llm/_fallback_support.py`, `preflight.py` | `fatal_exception_types`, `record_fallback_served`, `run_llm_preflight` | [Services](../core-modules/services.md) |
| Central per-plugin LLM policy | `baselith/core/services/llm/policy.py`, `runtime.py`, `baselith/core/middleware/plugin_context.py` | `PluginLLMPolicy`, `set_plugin_llm_policy_resolver`, `get_llm_service` | [Services](../core-modules/services.md) |
| A2UI blueprint schema | `baselith/core/a2a/a2ui.py` | `A2UIBlueprint`, `validate_blueprint`, component models | [A2A Protocol](../core-modules/a2a.md) |
| Signed mandate chain (money math in integer cents; signed conditions enforced, unknown keys fail closed) | `baselith/core/ap2/mandates.py`, `baselith/core/ap2/mandate_conditions.py`, `baselith/core/ap2/replay_guard.py` | `IntentMandate`, `CartMandate.total_cents`, `verify_chain` (`expected_merchant_id`, `max_cart_age_seconds`), `evaluate_intent_conditions`, `InMemoryReplayGuard`, `RedisReplayGuard` | [World Model](../core-modules/ap2.md#signed-intent-conditions) |
| AP2 payment execution + delegated commerce (verify → PSP → receipt → audit chokepoint; human-not-present buyer, conditions unconditional) | `baselith/core/ap2/payments.py`, `baselith/core/ap2/delegated.py`, `baselith/plugins/payments/` | `execute_payment`, `PaymentExecutor`, `PaymentReceipt`, `ReceiptStore`, `DelegatedPurchaseAgent`, `MockPSPAdapter` | [AP2](../core-modules/ap2.md#ap2-payment-execution-execute_payment) |
| Loop instrumentation on `AgentState` | `baselith/core/chat/agent_state.py` | `iteration_count`, `cost_usd`, `trajectory`, `record_tool_call()` | [Chat & RAG](../core-modules/chat.md) |
| OpenInference enrichment of LLM spans (opt-in, content capture separate) | `baselith/core/observability/openinference.py` | `openinference_llm_attributes`, `openinference_enabled`, `MAX_CONTENT_CHARS` | [Observability](../core-modules/observability-module.md#openinference-enrichment-openinferencepy) |

!!! note "Eval gating in CI"
    The three deterministic quality gates backed by the eval primitives above
    — `evals`, `red_team`, `fairness` — sit in `python_test`'s `needs` graph
    in `.github/workflows/ci.yml`, so they block the test→release path
    **structurally**, not only when configured as required checks in branch
    protection. Nondeterministic **LLM-as-judge** scoring runs on a schedule
    instead of gating merges: `.github/workflows/nightly-evals.yml` invokes
    `scripts/run_judge_evals.py` (judge: `RelevanceEvaluator`). Details:
    [Evaluation](../core-modules/evaluation.md#scheduled-judge-run).

### What is not gated

Every tool call the framework itself makes passes the chokepoint above. What is
below does not, and for it the controls of the chokepoint (contract, plugin
capability, tool hooks, redaction, approval, budget, rate limit, audit) do not
apply:

| Kind of executor | What stands in for the chokepoint |
|------------------|-----------------------------------|
| A plugin's own vision or computer-use loop, with its own action set | Its own tool filter. The `browser_agent` and `coding_agent` plugins are not among these: each action and each sandbox run is gated. |
| A copilot-style loop that calls the model with its own tool list and runs the tools directly | Whatever the loop itself applies. |
| Inbound MCP `resources/read` and `prompts/get` | They return data and run no tool. |

Three controls do not reach every executor that does pass it. An inbound MCP
call has no run to count against, so no budget and no idempotency ledger apply to
it; the client is told when the outcome of a call is unknown. A
`ParallelToolExecutor` keeps no ledger either, and never repeats a call. And the
single actions of a browser task, and the single sandbox runs of a coding task, are
not held for approval: the task is.

**Approval of workflow `HTTP` and `CODE` nodes is opt-in.** Hooks, the rate limit
and the audit trail see every node. With `WORKFLOWS_AUTONOMY_LEVEL`
set (`supervised`, `semi_autonomous` or `fully_autonomous`), a catalog run
carries a policy at that level, with its durable checkpoint as the approval
channel, and an `HTTP` node whose method is not `GET`/`HEAD`/`OPTIONS`
(`external_side_effect`) and every `CODE` node (`mutating`, or
`external_side_effect` when the sandbox has network) are held for approval
through `baselith/core/workflows/node_gate.py`, with the node's own call as the
approval preview. The category follows what the node does, never what its
definition claims. Unset, no node waits for a person, and the request's tool
contract and tool-call budget do not count these two kinds of node.

A core test, `tests/unit/core/orchestration/test_chokepoint_coverage.py`,
holds the two sets, and a third pin (`PINNED_NODE_GATE_CALLERS`) that the
handlers behind a gate helper still call it. It scans the source tree with `ast` and
compares every call of `enforce_tool_invocation`, `gate_call` and `governed_call` with a
pinned set, so an executor that stops calling it, or a new one that starts,
fails the test until the set is changed on purpose. The list of executors that
do not pass it, `KNOWN_UNGATED_EXECUTORS`, is documentation rather than
detection: the test only checks that each file it names still exists, so a
deleted executor forces the entry to be removed. A new executor that runs
model-chosen tools should call `governed_call`, and belongs in the pinned set and in
`_tool_surfaces.py`, which `test_tool_execution_paths.py` runs against a veto, a
failure and a lost answer.

That test pins who asks for permission. What each loop then does when a cap is
passed, an approval is pending or a tool fails is in the
[Execution Loop Contract](execution-loop-contract.md).

A plugin that owns a loop of this kind can send its tool calls through
`governed_call` itself, as the executors above do; the core does not
gate a loop it does not run.
