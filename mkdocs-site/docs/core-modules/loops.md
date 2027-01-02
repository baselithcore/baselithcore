---
title: Loop Engineering
description: Verifier-owned iteration, futility detection, lesson compaction and escalation
---

**Module**: `baselith/core/loops/`

A retry loop driven by a human is not a loop — it is a person pasting error
output back into a prompt. `baselith/core/loops/` encodes the four jobs that person
was doing for free: firing the next attempt, judging whether the goal is met,
remembering what already failed, and deciding when to stop and page someone.

---

## Module Structure

```text
baselith/core/loops/
├── __init__.py
├── fingerprint.py    # failure_fingerprint / failure_lines
├── stall.py          # StallGuard, StallVerdict  (futility detection)
├── lessons.py        # LessonLog, compact_evidence (context compaction)
├── engineered.py     # EngineeredLoop, AttemptContext, LoopOutcome
├── flow_handler.py   # LoopFlowHandler — orchestrator bridge
├── escalation.py     # build_default_escalation (human + webhook sink)
├── rubric.py         # RubricJudge, rubric_verifier (LLM-graded soft goals)
└── goal.py           # HardenedGoal, harden_goal (pre-flight interrogation)
```

---

## The verifier owns "done"

The model is rarely the bottleneck in a well-built loop — the verifier is. A
termination condition a shell script can check beats a smarter generator
every time, because the model never gets to declare victory on its own word.

```python
from baselith.core.loops import EngineeredLoop

async def verify() -> tuple[bool, str]:
    """Machine-checkable termination condition + evidence."""
    proc = await run_tests()
    return proc.returncode == 0, proc.output

async def act(ctx) -> None:
    await agent.run(f"{ctx.goal}\n\n{ctx.lessons}")

loop = EngineeredLoop(act=act, verify=verify, max_attempts=6, stall_threshold=3)
outcome = await loop.run("all tests pass and ruff reports zero errors")
```

If deciding "done" needs human judgment, fix the goal before building the
loop — `"improve the codebase"` never terminates.

---

## Futility detection

A watchdog notices when the agent **dies**. `StallGuard` notices when it is
alive, busy, billing, and getting nowhere: the *failure fingerprint* has not
changed for N attempts.

```python
from baselith.core.loops import StallGuard, failure_fingerprint

failure_fingerprint("FAILED test_orders.py::test_total - AssertionError")
# 'a41c92f0b3d7'  — stable across reruns, different per failure

guard = StallGuard(threshold=3)
verdict = guard.record(evidence)
if verdict.stalled:
    escalate(verdict.reason)
```

The fingerprint normalizes away everything a rerun would change (memory
addresses, timestamps, durations, temp paths, PIDs) and sorts the failure
lines, so ordering noise does not read as progress. Two attempts that fail
the same way hash identically even when the generated code differs — which
is precisely the case a failure *count* cannot see.

`threshold` must be >= 2: a single failure is never a stall.

---

## Lesson compaction

Failed attempts survive as **lessons**, not transcripts. One structured line
each — what was tried, how it failed — so attempt six is smarter than attempt
one instead of merely further from the top of the context window.

```python
from baselith.core.loops import LessonLog

log = LessonLog(max_lessons=10)
log.record(attempt=1, evidence=pytest_output, fingerprint="a41c92f0b3d7")
print(log.render())
# Previous attempts failed. Do not repeat these approaches:
# <untrusted_tool_output tool="lessons">Attempt 1 failed [a41c92f0b3d7]: FAILED
# tests/test_orders.py::test_total - ...</untrusted_tool_output>
```

The lines quote what a command printed, so they are sealed as data. Put the block in a
prompt as it is. `AttemptContext.last_evidence` is the raw output: seal it with
`wrap_untrusted` before a model reads it.

`EngineeredLoop` does this automatically and hands the rendered block to the
actor via `AttemptContext.lessons`.

---

## Escalation

The loop must be able to lose. Every non-success ending produces a
`LoopOutcome` whose `to_state()` is a resumable hand-off for the human who
picks it up:

| Status | Meaning |
|---|---|
| `success` | The verifier confirmed the termination condition. |
| `stalled` | Same failure fingerprint N times — no longer converging. |
| `exhausted` | `max_attempts` used up. |
| `budget_exceeded` | The attached `LoopBudget` hit a cap. |

Ordinary failure never raises: losing is a documented outcome, and an
`escalate` hook that itself fails is logged without masking the result. What the actor
raises to pause or end the whole run does leave the loop: a pending approval, a budget
spent inside the attempt, a run another executor took over, an administrator's stop.
Another attempt would only work past it. `budget_exceeded` is for the loop's own count.

```python
loop = EngineeredLoop(act=act, verify=verify, escalate=page_oncall,
                      budget=LoopBudget(LoopLimits(max_iterations=8)))
```

---

## Production wiring (`flow_handler.py`)

!!! note "Library API — not wired by default"
    Nothing in the default app registers a `LoopFlowHandler`; the intent below
    exists only once your host code registers it. (`StallGuard` is also used by
    the ReAct loop in `baselith/core/reasoning/react.py` when it is given a
    `stall_threshold`.)

The bare primitive above has no path to the orchestrator's machinery.
`LoopFlowHandler` closes that gap — mirroring
[`WorkflowFlowHandler`](workflows.md#orchestrator-bridge-workflowflowhandler),
an `EngineeredLoop` becomes a flow handler registered for an intent like any
other:

```python
from baselith.core.loops import LoopFlowHandler

def act_factory(goal: str, context: dict):
    async def act(ctx):                     # ctx: AttemptContext
        await agent.run(f"{ctx.goal}\n\n{ctx.lessons}")
    return act

def verify_factory(goal: str, context: dict):
    async def verify() -> tuple[bool, str]:
        proc = await run_tests()
        return proc.returncode == 0, proc.output
    return verify

orchestrator.register_handler(
    "fix_campaign", LoopFlowHandler(act_factory, verify_factory)
)
```

The factories build the per-request actor and verifier from
`(goal, context)`; constructor knobs mirror `EngineeredLoop`
(`max_attempts=6`, `stall_threshold=3`, `max_lessons=10`, plus an optional
`escalate` hook and an optional `pattern_store` — see
[Priming](#priming-the-first-attempt-primingpy)). The bridge wires each run
into the production machinery:

- the request's `LoopBudget` (`context["loop_budget"]`) bounds the attempts;
- the terminal `LoopOutcome` is persisted into the durable checkpoint
  (`plugin_data["loop_outcome"]`), so an escalated campaign is a resumable
  record, not a lost log line;
- every attempt writes a `loop_last_progress_at` heartbeat to the
  checkpoint, making a wedged campaign distinguishable from a slow one. It queues
  behind the run's other writes, so it cannot conflict with a step being saved;
- attempt progress is published on the
  [run-event stream](orchestration.md#structured-run-event-streaming-astream-events-equivalent);
- a non-success outcome escalates through the default sink below unless the
  caller supplies `escalate=`.

The result follows the orchestrator shape: `response` carries the verifier
evidence on success, or a failure summary with `error=True` otherwise, with
the full outcome under `metadata["loop"]`.

### Default escalation (`escalation.py`)

An `escalate` hook that defaults to `None` means most loops lose silently.
`build_default_escalation(human=None, webhooks=None, tenant_id="default")`
composes the two channels the framework already ships —
[`HumanIntervention.notify`](human.md#notifying) and webhook emission (event
`loop.escalated`, see [Webhooks](webhooks.md)) — into one best-effort hook:
every configured sink is attempted, a failing sink is logged and skipped,
and the loop's own finish path is never broken by its escalation. Both sinks
receive the resumable `LoopOutcome.to_state()` payload. With no channels
configured it degrades to a logged no-op — still better than `None`, because
the loss is at least visible in the logs. `LoopFlowHandler` builds this hook
from the request context (`human_intervention` / `webhook_service`) when
none is supplied.

### Priming the first attempt (`priming.py`)

The `LessonLog` makes attempt six smarter than attempt one — but attempt one
of every campaign still starts blind, re-discovering failure modes the
[wiki layer](skill-evolution.md) already recorded. `prime_lessons` fixes that
first-attempt blindness: it ranks the pattern store against the goal with
BM25 (over `title + summary` — no embeddings needed) and renders the top
hits as a compact, bounded context block:

```python
from baselith.core.loops import prime_lessons

primer = await prime_lessons("fix the flaky checkout tests", pattern_store, k=3)
# "Lessons from past campaigns:\n- [failure] …: …\n- [strategy] …: …"
```

The block is capped at `MAX_PRIMER_CHARS` (600 characters) with at most `k`
bullets (default `3`; `ValueError` when `k < 1`), drawn from `FAILURE_MODE`
and `STRATEGY` patterns (`RETIRED` always excluded). Nothing relevant means
an **empty string**, never filler.

`LoopFlowHandler(act_factory, verify_factory, pattern_store=store)` wires it
in: the goal handed to `EngineeredLoop.run` is prefixed with the primer, so
the **first** attempt starts informed — subsequent attempts additionally
learn from the loop's own `LessonLog` as usual, and the act/verify factories
always receive the raw goal. Priming is **fail-soft**: a store error logs
and runs the goal unprimed; the default `pattern_store=None` leaves behavior
byte-identical. See
[Skill Evolution › Distillation into retrieval](skill-evolution.md#distillation-into-retrieval)
for the few-shot side of the same loop.

### Rubric-graded verification (`rubric.py`)

Shell-checkable goals (tests green, file exists) satisfy the loop's
machine-checkable termination demand directly — but "the summary is clear
and complete" has no exit code. `RubricJudge` turns a caller-supplied rubric
into an LLM-graded score, and `rubric_verifier` adapts it to the loop's
`Verifier` signature:

```python
from baselith.core.loops import rubric_verifier

verify = rubric_verifier(
    "Every claim cites a source.\nThe summary is under 300 words.",
    output_provider=lambda: draft.text,   # called fresh each verification
    goal="produce a sourced summary",
    threshold=0.8,                        # DEFAULT_RUBRIC_THRESHOLD
)
```

The evidence carries the score and the judge's point-by-point feedback, so
failed attempts feed the lesson log. **Deterministic verifiers remain the
recommended default**: a graded rubric is a weaker oracle — it can be gamed
by a search and drifts with the judge model. Reach for it only when no
deterministic check exists.

### Goal hardening (`goal.py`)

An autonomous loop pays for every ambiguity in its goal: unclear scope means
wandering edits, an unstated verifier means the loop cannot end.
`harden_goal` runs the interrogation *before* the loop spends anything — one
cheap LLM call (catalog prompt `loop_goal_hardening`, see
[Prompt Registry](prompts.md#packaged-catalog-prompts)) that turns a loose
request into a `HardenedGoal` with explicit scope, machine-checkable
termination, budget and rollback plan:

```python
from baselith.core.loops import LoopFlowHandler, harden_goal

hardened = await harden_goal("fix the flaky checkout tests")
result = await LoopFlowHandler(act_factory, verify_factory).handle(
    hardened, context      # handle() accepts a raw goal or a HardenedGoal
)
```

Fail-soft by design: when the questionnaire cannot run or returns garbage,
the original goal is used unhardened — hardening is an upgrade, never a
gate.

---

## Futility inside the ReAct loop

`ReActAgent` carries two independent guards:

- `max_consecutive_tool_failures` (default `3`) — counts *how many* failures
  in a row;
- `stall_threshold` (default `None`, opt-in) — counts how many times the
  *same* failure came back, via the fingerprint above.

```python
agent = ReActAgent(tools=tools, stall_threshold=3)
```

A tool failing differently each time is still producing information; a tool
returning the identical error is burning budget. The second guard is off by
default — enabling it is an ops decision, not a silent behavior change.

---

## Related

- [Orchestration](orchestration.md) — `LoopBudget`, contracts, autonomy,
  durable checkpoints the flow handler persists into.
- [Human-in-the-Loop](human.md) / [Webhooks](webhooks.md) — the two channels
  the default escalation sink composes.
- [Reasoning](reasoning.md) — the ReAct loop the guards attach to.
- [Evaluation](evaluation.md) — the eval suite every self-modification is
  gated behind.
- [Optimization](optimization.md) — the prompt-critic loop that reads the
  failure logs a stalled loop leaves behind.
