---
title: Execution Loop Contract
description: What every execution loop guarantees, loop by loop, and the exceptions
---
<!-- markdownlint-disable MD013 -->

An execution loop is code that asks a model, or runs a tool, more than once to
finish one piece of work: an agent's turns, a ReAct trace, a swarm, a workflow
graph, a retry until the tests pass. BaselithCore has several, and each suits a
different shape of work. This page lists what you can rely on whichever one you
pick, and where a guarantee does not apply.

It is a contract between the loops, not a runtime they share: there is no base
class to inherit. A test suite runs every loop against every guarantee
(`tests/contracts/loop_contract/`), and the table below is checked against it, so this page cannot drift from what the code does.

---

## The Guarantees

| Guarantee | What goes wrong | What the loop does |
| --- | --- | --- |
| `provider_failure` | No model call succeeds | The run ends as failed: it raises, or returns a result that says so. It never returns something that looks like an answer. |
| `budget` | A cap of the request is passed (cost, tool calls, or iterations for a loop whose steps count as such) | The run stops there and starts no other call. The ending says it was a cap, so the caller can tell it from a failure. |
| `approval` | A tool call needs a person | The tool does not run, the run is paused, and the stored run still waits for the decision afterwards. |
| `lost_lease` | Another executor took the run over | This copy stops, so the work is not done twice. |
| `stop` | An administrator stops the agent or the tenant, and a step of the run meets the stop | The run ends with the stop and starts no other call. |
| `cancellation` | The run is cancelled while it waits | It stops where it is and starts nothing else. |
| `ledger` | The [effect ledger](../core-modules/orchestration.md#choosing-the-ledger-orchestrator_tool_ledger) is down, or the one the deployment requires is missing | Each effect is recorded. When the ledger cannot be reached, the call is made once, unrecorded. With `ORCHESTRATOR_TOOL_LEDGER=postgres` and no Postgres, no effect happens at all. |
| `envelope` | Text from outside holds instructions | It reaches a prompt only inside its `<untrusted_tool_output>` envelope, and cannot close the envelope itself. This covers results, and the message of a tool that failed. |
| `tool_failure` | A tool raises, or returns a failed `SkillResult` | The failure is stated as a failure, to the model or to the caller. |

The errors behind `budget`, `approval`, `lost_lease` and `stop` are not failures to recover
from. They steer the run. Code inside a loop that catches `Exception` must let
them through first:

```python
from baselith.core.orchestration.run_failure import steers_run

try:
    answer = await ask()
except Exception as exc:
    if steers_run(exc):
        raise  # a cap, an approval, a stop or a lost run: not ours to handle
    answer = fallback
```

---

## Loop by Loop

**yes**: holds in every case the suite tries. **no**: at least one case does not
hold; see [the exceptions](#known-exceptions). **–**: the question does not apply;
see [below](#where-a-guarantee-does-not-apply).

| Loop | `provider_failure` | `budget` | `approval` | `lost_lease` | `stop` | `cancellation` | `ledger` | `envelope` | `tool_failure` |
| --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `agent` | yes | yes | yes | yes | yes | yes | yes | yes | yes |
| `react_text` | yes | yes | yes | yes | yes | yes | yes | yes | yes |
| `react_native` | yes | yes | yes | yes | yes | yes | yes | yes | yes |
| `parallel_tools` | – | yes | yes | – | yes | yes | yes | yes | yes |
| `tot_mcts` | yes | yes | – | yes | yes | yes | – | – | – |
| `tot_bfs` | yes | yes | yes | yes | yes | yes | yes | yes | yes |
| `self_corrector` | yes | yes | – | – | yes | yes | – | – | – |
| `generate_workflow` | yes | yes | – | – | yes | yes | – | – | – |
| `swarm` | yes | yes | – | yes | yes | yes | – | yes | – |
| `simulation` | yes | yes | – | yes | yes | yes | – | yes | – |
| `colony_batch` | yes | yes | yes | yes | yes | yes | – | – | yes |
| `crew_sequential` | yes | yes | yes | yes | yes | yes | yes | yes | yes |
| `crew_parallel` | yes | yes | yes | yes | yes | yes | yes | yes | yes |
| `crew_hierarchical` | yes | yes | yes | yes | yes | yes | yes | yes | yes |
| `group_chat` | yes | yes | yes | yes | yes | yes | yes | yes | yes |
| `ensemble` | yes | yes | – | – | yes | yes | – | – | – |
| `debate` | yes | yes | – | – | yes | yes | – | – | – |
| `generator_challenger` | yes | yes | yes | yes | yes | yes | – | – | yes |
| `orchestrator` | yes | yes | yes | yes | yes | yes | – | – | yes |
| `orchestrator_stream` | yes | yes | yes | yes | yes | yes | – | – | yes |
| `engineered_loop` | yes | yes | yes | yes | yes | yes | – | yes | yes |
| `workflow` | yes | yes | yes | yes | yes | yes | yes | yes | yes |
| `coding_agent` | yes | yes | yes | yes | yes | yes | – | yes | yes |
| `browser_agent` | yes | yes | – | yes | yes | yes | yes | yes | yes |

| Name | Entry point |
| --- | --- |
| `agent` | `Agent.run` |
| `react_text`, `react_native` | `ReActAgent.run`, with and without native tool calls |
| `parallel_tools` | `ParallelToolExecutor.execute_parallel` |
| `tot_mcts`, `tot_bfs` | `TreeOfThoughtsAsync.solve`, by strategy. The `reasoning_agent` plugin runs on it. |
| `self_corrector` | `SelfCorrector.correct` |
| `generate_workflow` | `generate_workflow`, which drafts a graph from a description |
| `swarm`, `simulation` | `SwarmHandler.handle`, `SimulationHandler.handle` |
| `colony_batch` | `Colony.execute_batch` |
| `crew_sequential`, `crew_parallel`, `crew_hierarchical` | `Crew.run`, by process |
| `group_chat` | `GroupChat.run` |
| `ensemble`, `debate` | `PersonaEnsemble.generate_perspectives`, `InternalDebate.run` |
| `generator_challenger` | `GeneratorChallengerProtocol.run` |
| `orchestrator`, `orchestrator_stream` | `Orchestrator.process`, `Orchestrator.process_stream`: not loops, but what every handler runs in |
| `engineered_loop` | `EngineeredLoop.run` |
| `workflow` | `WorkflowExecutor.execute` |
| `coding_agent` | The verified loop behind `CodingAgent` |
| `browser_agent` | `BrowserAgent.execute_task` |

### Where a Guarantee Does Not Apply

- `parallel_tools`, `provider_failure`: it calls no model.
- `parallel_tools`, `self_corrector`, `generate_workflow`, `ensemble` and
  `debate`, `lost_lease`:
  it records nothing on the checkpoint, so it has nothing to lose.
- `tot_mcts`, `self_corrector`, `generate_workflow`, `ensemble` and `debate`,
  every guarantee about tools:
  it calls no tool.
- `swarm` and `simulation`:
    - `approval`: its sub-tasks are model calls, gated as reads that need no approval.
    - `ledger`: its sub-tasks are model calls with no effect to record.
    - `tool_failure`: it calls no tool; a failed sub-task is a failed model call.
- `browser_agent`, `approval`: the task is approved as a whole before it starts, and its single actions are not asked about.
- The loops that drive a function of the caller (`colony_batch`,
  `generator_challenger`, `orchestrator`, `engineered_loop`, `coding_agent`),
  `ledger` and, where nothing but that function writes the prompts, `envelope`:
  the work is the caller's own function, which makes, gates and records its calls.

---

## Known Exceptions

None: every guarantee that applies to a loop holds.

The list lives in `tests/contracts/loop_contract/known_exceptions.json` and only
gets shorter. When a listed case starts to hold, the suite fails until its entry is
removed.

---

## What the Suite Does Not Check

- **The time cap.** A model call and a tool call are cut at the request's deadline;
  no row moves the clock.
- **How soon a stop is met.** A run registered with the run control is cancelled at
  once. Anything else meets the stop at its next counted iteration or its next tool
  call, so a loop made only of model calls, outside such a run, goes on to its end.
- **Raw values for code.** A loop hands the code that called it what a tool really
  returned: `ToolResult.result`, `AttemptContext.last_evidence`, the output of a
  workflow. Code that puts one in a prompt seals it first, with
  `ToolResult.for_prompt()` or `wrap_untrusted`.
- **What a workflow treats as outside text.** An LLM or AGENT node seals what came
  from a TOOL, HTTP, RETRIEVE, CODE, SUBGRAPH or ITERATION node, also through the
  nodes that pass it on. It does not seal the run's own input, what a model wrote, or
  a variable set by a handler of your own.
- **A click that happened in a lost browser.** A browser task is one unit: an
  interrupted one is not resumed in the middle, and one that had clicked or typed is
  not run again.
- **Text handed between agents.** What one agent of a crew or a chat tells the next
  is governed by the
  [handoff policy](../core-modules/agent.md#handing-output-from-one-task-to-the-next),
  which passes it on as it is by default. The `envelope` row is about what comes from
  tools, memory and pages.
- **Work in a thread.** Python cannot interrupt a thread: a synchronous tool that
  was already running when the run was cancelled finishes, and its result is
  dropped.
- **An agent with a policy of its own.** A typed agent pauses for an approval when
  the request's policy governs it. Given an `AutonomyPolicy` of its own and no
  one to ask, it refuses the call and tells the model so.

---

## Adding a Loop

A new loop cannot be added unnoticed. The suite follows calls through the source
tree and finds every function that repeats a model call or a tool call, in a loop,
in a comprehension or by calling itself. One it does not know fails the build.

1. If the loop runs an agent's work, describe it in
   `tests/contracts/loop_contract/`: how to run it on the scripted model, and how
   its result says that it failed, paused or ran out of budget.
2. Run the suite, and fix what does not hold. A loop has no exceptions to start from.
3. Copy the table the suite prints into this page.
4. If it is not an execution loop (a retry of one call, a job, an evaluation), list
   it in `other_loops.py` under the reason.

The search reads names, not types. It does not see a loop that only calls back a
synchronous function it was given.

```bash
python -m pytest tests/contracts/loop_contract --no-cov
```
