---
title: Optimization Loop
description: Automated prompt tuning and agent performance optimization
---

The `baselith/core/optimization` module implements an active learning loop that monitors agent performance and suggests (or applies) improvements to system prompts.

!!! note "Library API — not wired by default"
    The default app never starts an `OptimizationLoop` and never calls
    `PromptOptimizer`, `auto_tune`, `compile_prompt`, the evolutionary
    search or `ContrastiveRefiner`: the "autonomous process" below runs only after host code calls
    `OptimizationLoop.start()`, which subscribes it to evaluation events. The
    one piece the running app uses is `baselith.core.optimization.caching.RedisCache`,
    behind the vector-store search cache.

## Overview

The optimization system closes the gap between deployment and peak performance by analyzing user feedback and LLM metrics to identify behavioral gaps.

**Key Components**:

- **PromptOptimizer**: The central intelligence that identifies underperforming agents.
- **Optimization Loop**: An autonomous process that periodically runs audits and generates suggestions.
- **Active Learning**: Uses negative feedback as a dataset for refining agent instructions.

---

## How It Works

```mermaid
flowchart LR
    Feedback[User Feedback] --> Collector[FeedbackCollector]
    Collector --> Optimizer[PromptOptimizer]
    Optimizer --> LLM[Meta-Prompting]
    LLM --> Suggestion[New System Prompt]
    Suggestion --> Apply[Apply to Agent]
```

---

## Prompt Optimizer

The `PromptOptimizer` uses a "Meta-Prompting" strategy to generate better instructions based on specific criticisms.

### Triggering Optimization

```python
from baselith.core.optimization.optimizer import PromptOptimizer
from baselith.core.learning.feedback import FeedbackCollector

optimizer = PromptOptimizer(FeedbackCollector())

# Analyze performance and get suggestions
suggestions = await optimizer.analyze_performance(threshold=0.5)

for item in suggestions:
    print(f"Agent: {item.agent_id}")
    print(f"Issue: {item.issue_type}")
    print(f"Suggestion: {item.suggestion}")
```

### Automated Tuning

The system can automatically generate and apply a new prompt if an `apply_fn` is provided.

```python
async def update_agent_config(agent_id, new_prompt):
    # Logic to persist the new prompt
    return True

result = await optimizer.auto_tune(
    agent_id="researcher",
    apply_fn=update_agent_config,
    dry_run=False
)

if result.applied:
    print(f"Optimized prompt applied to {agent_id}")
```

---

## Eval gate on auto-tune (`BASELITH_OPTIMIZER_EVAL_GATE`)

`auto_tune` can rewrite an agent's system prompt from production feedback —
self-modification that, ungated, ships whatever the meta-prompt produced.
`baselith/core/optimization/tune_gate.py` holds the non-negotiable between generation
and application. **Off by default this release**: with
`BASELITH_OPTIMIZER_EVAL_GATE=true`, the candidate must pass a
`TuneEvaluator` before `apply_fn` runs.

- **`TuneEvaluator`** is an async `(agent_id, candidate_prompt) -> score in
  [0, 1]` — typically an adapter over
  [`PromptEvaluator`](evaluation.md#evaluator-case-definition) or the
  regression runner, replaying the agent's suite against the candidate. It
  is a constructor parameter: `PromptOptimizer(collector,
  tune_evaluator=...)`.
- **Strictly fail-closed when enabled**: no evaluator configured, a raising
  evaluator, or a score below the threshold (`DEFAULT_TUNE_THRESHOLD =
  0.9`) all refuse the application.
- **Accepted candidates get a version.** The candidate is registered as the
  next `PromptVersion` in the prompt registry under the name
  `agent:<agent_id>`, labelled `candidate` — the change has a diff, a
  version and a rollback path instead of vanishing into a mutable string.
- **Both outcomes are audited** as `self_modify.apply` /
  `self_modify.reject` (action `prompt_tune.gate`) — see
  [Audit Trail](audit-trail.md#self-modification-self_modify). Below
  `FULLY_AUTONOMOUS`, prompt tuning falls under the `self_modify`
  [autonomy category](orchestration.md#autonomypolicy-three-tier-spectrum).

```python
from baselith.core.evaluation.prompt_eval import PromptEvaluator
from baselith.core.optimization.optimizer import PromptOptimizer

async def replay_suite(agent_id: str, candidate_prompt: str) -> float:
    report = await PromptEvaluator(candidate_prompt).run(suites[agent_id])
    return report.pass_rate

optimizer = PromptOptimizer(FeedbackCollector(), tune_evaluator=replay_suite)
```

The reusable gate itself is `review_candidate(agent_id, candidate_prompt,
evaluator, threshold=..., register_as=...)` in
`baselith.core.optimization.tune_gate`, for callers applying tuned prompts outside
`auto_tune`.

---

## Evolutionary search (`baselith/core/optimization/evolution/`)

`PromptOptimizer` refines one prompt from feedback; the evolution package
runs a **population** search (GEPA/AlphaEvolve-style) over versioned text
artifacts — prompts, skills, configs — scored per evaluation instance.

- **`CandidateArchive`** — bounded candidate store with a **per-instance
  Pareto frontier**: a candidate stays on the frontier iff it holds the
  strict best score on *at least one* evaluation instance (exact ties go to
  the earliest generation, then earliest insertion). A scalar-only
  leaderboard collapses the population onto one gradient and loses every
  specialist; here diverse partial winners survive as mutation material.
  When full, `add` evicts the worst **off-frontier** member only
  (lowest scalarized fitness, unevaluated first); if every member is on the
  frontier the add is rejected and logged — frontier knowledge is never
  silently dropped.
- **`ReflectiveMutator(generate, max_changed_lines=20)`** — asks the model
  to reflect on the parent's concrete failures and return a complete
  revision changing at most N lines, then **verifies that bound with a real
  `difflib` diff** (a replaced line counts once; insertions and deletions
  count per line). The prompt *requests* the limit; the code *enforces* it.
  Oversized, empty, or identical outputs are rejected (`None`), never
  trimmed. A line count alone lets one line of any length through, so
  `max_changed_bytes=` bounds the UTF-8 size of the changed blocks from the same
  diff (the larger side of each; `None`, the default, leaves it unbounded), and
  `frame_failures=` renders the failure notes into the prompt after they are cut,
  for a caller whose notes are another party's text and have to be marked as data.
  `SkillProposer` uses it for its second consumer: revising a managed
  skill that already exists (see
  [Skill Evolution](skill-evolution.md#components)).
- **`EvolutionEngine`** — the budgeted loop: sample a parent from the
  Pareto frontier with a seeded RNG (`rng_seed` for deterministic tests),
  mutate it with failure notes from its **3 worst-scoring instances**,
  evaluate the child on the training instances, archive it. Every
  archive-accepted child emits a `SELF_MODIFY_PROPOSE`
  [audit event](audit-trail.md#self-modification-self_modify) — mutation is
  self-modification and stays on the audit trail.

```python
from baselith.core.optimization import (
    CandidateArchive,
    EvolutionBudget,
    EvolutionEngine,
    EvolutionReport,
    ReflectiveMutator,
)

async def generate(prompt: str) -> str:
    return await llm_service.generate_response(prompt)

async def evaluate(content: str, instances) -> dict[str, float]:
    # Score `content` on each instance id; scores in [0, 1].
    return {i: await run_case(content, i) for i in instances}

engine = EvolutionEngine(
    CandidateArchive(max_candidates=50),
    ReflectiveMutator(generate, max_changed_lines=20),
    evaluate,
    budget=EvolutionBudget(
        max_generations=10, max_candidates=20, max_evaluations=30
    ),
    holdout_instances=["case-09", "case-10"],
    rng_seed=42,
)
report: EvolutionReport = await engine.run(seed_prompt, instances=case_ids)
report.best.content        # best-overall candidate by scalarized fitness
report.holdout_regressed   # evaluator-gaming signal — see below
report.generations_run, report.evaluations_used
```

**Budgets are hard bounds, enforced exactly**: `max_generations` caps
mutation/selection rounds, `max_candidates` caps candidates ever created
(seed included), `max_evaluations` caps evaluator calls spent searching.
One "evaluation" is one evaluator call (it scores a whole instance set).

**Anti-gaming holdout**: `holdout_instances` are subtracted from every
training evaluation and scored only once, at the end. A best candidate
whose holdout mean falls below the seed's is flagged
`holdout_regressed=True` — the classic signature of a candidate that
learned the evaluator instead of the task. The run still reports its best;
**the landing decision belongs to the caller**, mirroring the eval-gated
posture of the tune gate. The terminal holdout audit always runs — it is
counted in `evaluations_used` but never skipped to stay under
`max_evaluations`.

---

## Contrastive refinement (`baselith/core/optimization/refinement/`) {#contrastive-refinement}

The evolution engine needs a scorer and `compile_prompt` needs eval cases.
Most work an agent meets has neither: it is a task nobody wrote a grader for.
`ContrastiveRefiner` improves an agent's configuration anyway, from the one
signal that is always available — **what the agent did** — and never from a
reference answer, a rubric or a score.

The unit it refines is a **bundle**: `{component name: text}`, the pieces an
agent is configured with (system prompt, standing rules, tool guidance, a
skill body). A `Surface` says which names exist and which are always in
context:

```python
from baselith.core.optimization.refinement import Surface

surface = Surface(
    always_on=("system_prompt", "guardrails"),   # in context on every run
    on_demand_prefixes=("skills/",),              # loaded only when used
    always_on_max_chars=12_000,                    # cap on the standing text
)
```

One refinement on one task is three moves, then a choice and a record:

1. **Two proposals.** From runs of the unchanged bundle, two authors each propose
   edits through one lens: *procedure* (how the agent works, whatever the
   subject) and *domain* (what a practitioner of the field knows). Keeping the
   lenses apart stops a proposal from being a vague average of both.
2. **A run each.** Each proposed bundle runs the **same task** once. The contrast
   between runs is the evidence: an edit is judged by what changed in the run,
   not by how sensible it reads.
3. **A merge.** A composer merges what the runs support, component by
   component, naming for each one the candidate it takes it from (or writing a
   merged text). The composed bundles run too.
4. **A blind choice.** The delivered result is picked by
   [blind selection](evaluation.md#blind-selection) among the composed runs
   and, by default, the runs of the unchanged bundle — so *no change* stays a
   live outcome and a refinement never has to ship an edit to justify itself.
   A composed bundle whose result is the very text an unchanged run delivered
   is not adopted either: it showed no benefit on this task, and standing text
   is never free.
5. **A record.** A reflector records what each edit did (`helped`, `hurt`,
   `no_observed_effect`, `confounded`) and at most one transferable lesson.

```python
from baselith import Agent
from baselith.core.optimization.refinement import (
    ContrastiveRefiner,
    agent_executor,
)
from baselith.core.skill_evolution import InMemoryPatternStore

def build(bundle):                       # what each component means is yours
    return Agent(system_prompt=surface.always_on_text(bundle), tools=tools)

refiner = ContrastiveRefiner(
    surface,
    agent_executor(build),               # or any (bundle, task) -> Execution
    pattern_store=InMemoryPatternStore(),
)
report = await refiner.refine(task, base_bundle, k=1, source=source_material)

report.adopted          # the bundle to use from here on (== base when nothing earned its place)
report.changed          # False is a valid outcome, not a failure
report.output           # the result delivered for this task
report.stages           # every proposal and composition, with its reasons or its rejection
report.probes           # every run, by label; a probe never carries a score
report.edit_verdicts    # what the record shows each edit did
report.lesson           # the one lesson the record supports, or None
report.executions, report.llm_calls, report.cost_usd
```

`agent_executor(build)` covers the in-process `Agent`; anything else that can
run the task — a crew, a workflow, a remote service — is an executor too, as
long as it returns the deliverable as text and, ideally, a trajectory. The
richer the trajectory (tool calls, errors, retries), the more an author has to
point at.

### The budget `k`

| `k`, `mode` | What it spends |
| --- | --- |
| `k=1` | one step: two proposals, a run of each, one merge |
| `k`, `"parallel"` | width: `k` independent proposals per lens from the same runs, then `k` independent composers; `report.overlap` (mean line overlap of the composed bundles, `1.0` = all the same) says whether the width explored anything |
| `k`, `"sequential"` | depth: `k` rounds, each proposing against the previous checkpoint with every earlier round in view. A checkpoint is shown with its own run as evidence, and the runs of the original configuration apart, labelled as such; the last composer may restore an earlier checkpoint |

Either way the bounds are fixed by construction: at most **`4k` runs of the
task** (`k` of the unchanged bundle, `2k` proposals, `k` compositions) and
**`6k + 4` model requests**: two per proposal and per composition (the answer
and, when it is rejected or unreadable, one more), two for the blind selection
and two for the record (each may spend one repair re-prompt). `report.llm_calls`
counts the answers asked for, so it tops out at `6k + 2`. A bundle equal to the
base is never re-run, and a composition that adopts a proposal whole reuses
that proposal's run, so the real numbers are usually lower. `k` is capped at
`MAX_K = 8`. The two values of `mode` are the `Mode` type, exported next to
the refiner.

Three more constructor arguments shape a run:

| Argument | Default | Effect |
| --- | --- | --- |
| `select_from` | `"mixed"` | `"mixed"` lets the runs of the unchanged bundle compete in the blind selection, so *no change* can win. `"finals"` chooses among the composed bundles only; with a single composed bundle that one is adopted without a judge. Any other value is refused |
| `max_concurrency` | `4` | Task runs and model requests in flight at once |
| `min_lesson_observations` | `1` | How many times a lesson must have been learned before a later refinement is shown it (see [Lessons carry over](#lessons-carry-over)) |

### When a part fails

Once it has started, `refine` does not raise for anything a model, a budget
stop, your executor or your `extra_check` does. Each failure has one outcome,
and the reason is on the report:

| What fails | What happens |
| --- | --- |
| The executor raises, or returns something that is not an `Execution` | That run is a probe with `delivered=False` and the error; the authors are told it delivered nothing |
| An author's answer is unreadable or breaks a rule | It is asked once more with the reasons; then the stage inherits its parent (`Stage.fell_back`) |
| An authoring request fails for any other reason (provider down, cost budget spent, a broken prompt override) | The stage inherits its parent at once |
| `extra_check` raises | The bundle is rejected, as if the check had named a problem |
| The blind selection has no judge (`decided_by` is `fallback`) | The unchanged configuration is kept. An unjudged change is never adopted |
| The reflector fails, or the pattern store refuses the lesson | The decision stands; `edit_verdicts` is empty, or the lesson stays on the report with `pattern_id=None` |

The detail of a failure (`Stage.error`, `Probe.error`, `choice.error`) is on the
report, for the caller. The logs carry a reason code and the exception type
only: an error text can quote the task or a model's answer, and that does not
belong in a log line.

`refine` raises `ValueError` only before anything runs: an empty task, a `k`
out of range, an unknown mode, or a base bundle that breaks its own surface.

### Model proposes, code disposes

Every prompt asks; the code checks the answer before anything runs it.

- **The surface is enforced.** A component name off the surface, standing text
  over `always_on_max_chars`, an oversized component, or a bundle with no
  always-on text left is rejected. So is your own invariant, passed as
  `extra_check=` (`bundle -> problems`). An on-demand name is a prefix followed
  by a plain identifier (letters, digits, `_ . - /`, at most 80 characters):
  the name is model-written too, and nothing else is accepted as one.
- **An edit must cite a run.** A proposed edit with no moment in a run behind
  it, or a composition decision that changes a component with no evidence, is
  rejected: an edit that cannot name what it answers is a guess that costs
  context.
- **A rejection is fed back once.** The problems go back to the author as
  the code states them; a second invalid answer makes the stage inherit its parent
  (`Stage.fell_back`, with the reason in `Stage.error`). An author that fails
  never makes the result worse than the base.
- **Everything shown to a model is data.** Runs, candidate texts and earlier
  lessons are cleaned of hidden characters, bounded and wrapped in the
  untrusted-content envelope; a composer names sources by label, so text the
  code already holds is never echoed back through a model. A name is printed
  outside the envelope only when it is a plain identifier; a rejected name
  that is not one is never quoted back. `max_evidence_chars` is the allowance
  of one item (a run output, a trajectory, a component); a section listing
  more than four items splits that same total between them, so a wide or deep
  refinement cannot grow a prompt without bound.
- **Model-written text is vetted before it is adopted.** A changed component
  flagged by the [indirect-injection scan](guardrails.md) or carrying an HTML
  comment is rejected, and the rejection never quotes the offending text. Text
  put back exactly as the base bundle had it is yours, and is not vetted.
- **A lesson needs support.** It is kept only when every field is present, at
  least one edit was judged `helped` or `hurt` (a lesson resting only on
  `confounded` entries is a guess), and its text is not flagged by the
  indirect-injection scan.
  The verdicts are first held against the outcome: `helped` on a component
  the adopted configuration did not change is recorded as `confounded`,
  because the composer or the blind selection read the same runs and did not
  keep the edit.

### Lessons carry over

A kept lesson becomes a [wiki pattern](skill-evolution.md#components) of kind
`refinement` in the `pattern_store` you pass — tenant-scoped, deduplicated by a
fingerprint of its cue and operation, so the same lesson learned twice is one
pattern observed twice. The kind is its own on purpose: a lesson is about
editing a configuration, so it is never primed into a loop nor distilled into
a few-shot example, which is what the wiki's `failure_mode` and `strategy`
patterns are for. The next refinement reads only `refinement` patterns and
shows the live ones to its authors as hypotheses to re-check against the runs
in front of them, never as facts. Without a store the lesson stays on the
report.

Which lessons are shown follows the wiki's own lifecycle: a lesson you
promoted in the store is always shown, a retired one never, and a candidate
once it has been learned `min_lesson_observations` times. The default of `1`
shows a lesson learned once. Two refinements merge into one pattern only when
they word the cue and the operation the same way, so a higher value keeps most
one-off lessons out: use it when the authors are small models, whose single
lessons are the weakest, and promote the lessons you have read and agree with.

### What it does not do

- **It applies nothing.** `refine` returns the bundle it would adopt and records
  a `SELF_MODIFY_PROPOSE` [audit event](audit-trail.md#self-modification-self_modify)
  (component names and digests, never the text) when that bundle differs from
  the base. Landing it — in the [prompt registry](prompts.md), in a managed
  skill, in your own store — is the caller's decision.
- **It is not a grader.** Blind selection picks the result that best answers
  the request among those produced; it cannot make a wrong answer right, and an
  author no stronger than the agent it is refining rarely sees what that agent
  missed. Give the refiner (`llm_service=` / `model=`) a model at least as
  capable as the one doing the work.
- **It does not disable caches.** The `k` runs of the unchanged bundle are
  useful because they differ; an executor that returns a cached response for a
  repeated prompt makes them identical and hides the divergences an author
  looks for.

The prompts are served from the [prompt catalog](prompts.md#packaged-catalog-prompts)
(`refinement_propose`, `refinement_lens_procedure`, `refinement_lens_domain`,
`refinement_compose`, `refinement_reflect`), so a deployment can version and
override them like any other.

---

## DSPy-lite prompt compilation (`compile_prompt`)

`baselith/core/optimization/compile.py` closes the loop from the other end: instead
of mutating prose, `compile_prompt` **bootstraps few-shot demonstrations**
from the base prompt's own passing answers and lands the winner through the
same eval-gated, candidate-labelled registry path as the tune gate.

```text
trainset + metric -> bootstrap demos -> candidate -> eval gate -> registry
```

```python
from baselith.core.evaluation.prompt_eval import EvalCase
from baselith.core.optimization import compile_prompt

trainset = [
    EvalCase(
        name="refund",
        user_input="I want a refund for order 1234",
        expected_keywords=["refund policy"],
    ),
    # ...
]

result = await compile_prompt(
    "support_triage",           # registry name
    base_prompt,
    trainset,
    llm_service=llm_service,
    k_demos=4,                  # default
    valset=heldout_cases,       # strongly recommended — see below
)
result.improved                 # candidate strictly beat the baseline
result.registered_version       # registry version landed, or None
result.template                 # base prompt + "## Examples" block
result.demos                    # selected (input, output) pairs
```

How it works:

1. The base prompt runs over the *trainset*; up to `k_demos` passing
   `(input, response)` pairs are harvested as demonstrations. Selection
   prefers the **shortest responses** (prompt economy) and breaks length
   ties by case name, so it is deterministic across runs.
2. The demos are appended to the base prompt as a `## Examples` block
   (`User:`/`Assistant:` pairs).
3. Baseline and candidate are scored on the evaluation set; the candidate
   is gated on `pass_rate` **strictly greater** than the baseline's.
4. An improved candidate (with `register=True`, the default) lands in the
   prompt registry as the next version labelled `candidate` — tune-gate
   semantics: a diff, a version and a rollback path. Either outcome is
   audited as `self_modify.apply` / `self_modify.reject` (action
   `prompt_compile.land`).

A bootstrap with **zero passing cases returns early** — an un-demoed copy
of the base prompt is never registered.

!!! warning "Use a held-out `valset`"
    With the default (`valset=None`, trainset-as-valset) the candidate is
    scored on the very cases its demos were harvested from, which
    **optimistically biases** the result. Pass held-out cases for the
    baseline-vs-candidate comparison whenever you intend to land the
    output.

---

## Result cache (`baselith/core/optimization/caching.py`)

`RedisCache` namespaces every key by tenant: `{prefix}:{tenant_id}:{cache_prefix}:{key}`.
The tenant id comes from `get_tenant_or_default()` rather than
`get_current_tenant_id()` — a deliberately lenient lookup, since the id only
scopes a Redis key and is not an access boundary. Callers running outside a
request (a background job, a CLI invocation) share the `"default"` prefix
instead of raising under `strict_tenant_isolation`.

The vector store imports this module for its search cache, so it sits on the
import path of every serving process. The package `__init__` therefore
resolves its exports on first access ([lazy loading](../advanced/lazy-loading.md)):
importing `baselith.core.optimization.caching` no longer loads the prompt
compiler, the evolution engine and the evaluation package along with it.
`from baselith.core.optimization import compile_prompt` and every other
package-level import keep working unchanged.

The vector-backed semantic cache keeps its answers in a collection of its own, created
with `lexical=False`: prompts are matched by meaning only, so the collection gets no
keyword index when [hybrid search](services.md#hybrid-search) is on.

---

## Configuration

| Variable                      | Default | Description                                                |
| ----------------------------- | ------- | ---------------------------------------------------------- |
| `BASELITH_OPTIMIZER_EVAL_GATE` | unset (off) | Gate `auto_tune` applications behind the tune evaluator |

The flag is read by the shared boolean parser: `1`/`true`/`yes`/`on` turn it
on, and an unrecognised value keeps it off with a warning
([Configuration › Boolean environment flags](config.md#boolean-environment-flags)).

The remaining knobs are constructor/method parameters, not env vars:
`analyze_performance(threshold=0.5)`, `auto_tune(dry_run=True)`, and
`OptimizationLoop(threshold=0.5)`.

---

## Best Practices

!!! tip "Human-in-the-Loop"
    It is highly recommended to run optimization in `dry_run=True` mode first, reviewing suggestions before allowing the system to modify prompts automatically.

!!! note "Feedback Quality"
    The quality of optimization depends directly on the quality of feedback comments. Encouraging users to provide specific reasons for low scores significantly improves the automated tuning results.
