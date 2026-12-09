# metacog-agent-kernel

**A metacognitive, self-evolving agent kernel.** It decomposes a goal into a dependency DAG,
gates every action against risk and confidence, verifies the result against criteria it declared
*before* acting, and writes what it learned into memory so the next run starts smarter.

[![CI](https://github.com/hank3149-hue/metacog-agent-kernel/actions/workflows/ci.yml/badge.svg)](https://github.com/hank3149-hue/metacog-agent-kernel/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-blue)
![License](https://img.shields.io/badge/license-MIT-green)
![Dependencies](https://img.shields.io/badge/runtime%20dependencies-0-brightgreen)

- **Zero runtime dependencies for the base install.** Pure standard library: `sqlite3`, `ast`, `json`, `threading`, `pathlib`.
- **Offline by default.** The reference planner and critic are deterministic, so the loop is fully
  testable without an LLM, an API key, or a network.
- **430+ tests** with optional extras installed, covering both permitted execution and blocked actions.

```
cold: plan=recovery-discover attempts=2 confidence=0.58 steps=5
warm: plan=memory-primed    attempts=1 confidence=0.84 steps=4
```

---

## v0.3.0.dev0 — evidence-first ledger, idempotency gating, and scoped evolution

Building on `0.2.2.dev3`, the kernel now fuses an evidence-oriented ledger and
scoped evolution discipline while keeping **zero runtime dependencies**:

- **Tamper-evident `EvidenceLedger` (`ledger.py`)**: SQLite append-only event log
  with `BEFORE UPDATE`/`BEFORE DELETE` triggers, SHA-256 hash chaining, canonical
  JSON + strict duplicate-key/NaN rejection, and symlink/path-traversal guards.
- **Idempotency & pending-effect gating**: `operation_key` + `request_digest`
  prevents duplicate side effects and detects conflicting reuses; `effect_unknown`
  or timed-out runs block new runs until explicitly reconciled (`confirm_stopped=True`).
- **Evidence-first state derivation**: `derive_state()` computes `passed`,
  `failed`, `unknown`, `unverified`, `stale`, or `blocked` from input snapshots
  and latest verified runs—never from agent self-narration—and preserves
  `human_pending` for `human_verifiable` / `mixed` tasks.
- **Scoped evolution & overlay composition (`evolution.py`)**: `PromotionGate`
  separates `execution-local`/`project` proposals from `core` promotion (requiring
  multi-domain evidence and explicit human approval), and `compose_overlays()`
  rejects rule conflicts or weakened restrictions instead of silent overrides.

```bash
metacog-agent run 'inspect workspace' --workspace . --ledger .metacog/ledger.sqlite --operation-key op-1 --auto-propose-evolution
metacog-agent ledger verify --ledger .metacog/ledger.sqlite
metacog-agent evolve list --ledger .metacog/ledger.sqlite
```

## v0.2.2.dev3 — durable concurrent memory and optional one-time approvals

The original offline kernel stays dependency-light. File-backed lesson updates now use
SQLite writer-reserved transactions and a per-connection lock, avoiding lost
updates when several workers share a memory database. Schema version mismatches,
nonfinite reinforcement and unbounded decay inputs are rejected. Decay now
covers all lessons rather than only the first display page.

For operator-owned, exact-action one-time approvals, configure an optional
`ApprovalLedger` **outside the agent's authority**. Example of the *trusted*
operator part of an integration:

```python
from metacog_agent import ApprovalLedger, Guardrail

# `request` comes from an independently computed Guardrail.request_approval.
# The authenticated operator must inspect and approve the exact request.
with ApprovalLedger("operator-private/approvals.sqlite") as approvals:
    token = approvals.issue("authenticated-operator-id", request, ttl_seconds=60)
    guardrail = Guardrail(approver=approvals.bind("authenticated-operator-id", token))
    # Install guardrail in a kernel; the token can approve only once.
```

**This example does not authenticate an operator.** Keep grant issuance and the
ledger file in a separate trusted host service, never accessible to planner or
untrusted plugin Python. Never log approval tokens. The historical `approve_all`
callback is for tests and controlled demos, not production step-up authentication.
See `docs/hardening-audit-2026-12-06-pass7.md` for fail-first evidence and
additional limits. NPU diagnostics remain read-only and do not measure execution.

## Table of contents

0. [What shipped in 0.2](#what-shipped-in-02)
1. [Why this exists](#why-this-exists)
2. [Architecture](#architecture)
3. [The loop, stage by stage](#the-loop-stage-by-stage)
4. [The algorithms, with the actual numbers](#the-algorithms-with-the-actual-numbers)
5. [Quick start](#quick-start)
6. [CLI reference](#cli-reference)
7. [Walkthrough: one goal, two runs](#walkthrough-one-goal-two-runs)
8. [Benchmark](#benchmark)
9. [Extending the kernel](#extending-the-kernel)
10. [Safety model and honest limitations](#safety-model-and-honest-limitations)
11. [Repository layout](#repository-layout)
12. [Development](#development)
13. [Roadmap](#roadmap)
14. [License](#license)
15. [About the author](#about-the-author)

---

## What shipped in 0.2

The original execution loop remains synchronous, deterministic, and offline by default.
New subsystems are opt-in and can be used independently.

| Component | Entry point | Trust boundary |
| --- | --- | --- |
| Model-assisted planning | `LLMPlanner` / `LLMBackend` | LLM proposes bounded, allowlisted read-only DAG variants; the original success criteria, risk and confidence are preserved |
| Temporal memory | `TemporalCausalGraph` / `MemoryStore.causal_graph()` | Explicit evidence and provenance; historical queries exclude future records |
| Scenario mapping | `ScenarioMapper.compare()` | Read-only hypothetical paths, bounded deterministically. Scores rank paths; they are not causal probabilities |
| Parallel execution | `execute_readonly_dag()` | Explicit local read allowlist plus the existing guardrail and reserved run budget; no unattended writes or approvals |
| MCP | `MCPReadBridge`, `open_stdio_bridge()` | Operator-approved stdio process and exact tool aliases; no automatic discovery or model-selected destination |

```bash
pip install .
metacog-agent run 'inspect workspace' --workspace . --read-only --memory :memory:
python examples/llm_backend.py
```

A real provider is separate from the offline example. Install and choose it explicitly:

```bash
pip install '.[compatible]'
metacog-agent run 'inspect workspace' --read-only --memory :memory: \
  --backend compatible --base-url http://127.0.0.1:11434/v1 \
  --model YOUR_INSTALLED_MODEL --allow-inference
```

For cloud use, install `.[openai]` or `.[anthropic]`, set the corresponding SDK's API
key in the environment, explicitly choose the provider/model, and pass
`--allow-inference`. The planner sends a generic objective unless `--share-goal`
is added. Use `--allow-path relative/name` only for path names you are comfortable
sending to that provider. Environment keys do not enable network I/O by themselves.
Timeouts, unavailable SDKs and invalid candidates fall back to the prior planner;
provider refusals stop the model-assisted run without fallback. Successful schema
parsing does not grant authority. Neither raw model output nor any provider exception
body is added to traces; **ordinary kernel traces still contain local goals/actions**.

See [architecture and limits](docs/architecture-v0.2.md) for scope, verification,
and upgrade guidance. Run `python examples/causal_scenario.py` and
`python examples/async_read.py` after installing the project to try the new parts offline.

## Why this exists

Most "agent" code is a prompt in a `while` loop. It plans once, trusts the plan, and forgets
everything when the process exits. This kernel takes the opposite position on four points:

| Principle | In practice |
| --- | --- |
| **A plan is a hypothesis, not an instruction** | The planner emits *several* candidate DAGs and the kernel scores them by expected value. |
| **Permission is a computation, not a vibe** | Every tool call is scored for risk and gated against a confidence threshold before it runs. |
| **Success is measured, not asserted** | Success criteria are declared during planning and checked by a critic against the filesystem and node outputs. |
| **Experience must change behaviour** | A run ends by distilling weighted lessons that the planner reads on the next run — and it is tested that they change the plan. |

The result is small enough to read in an afternoon and structured enough to extend into an
LLM-backed agent: swap the planner, keep the gate, the critic, the memory, and the trace.

---

## Architecture

```
                        ┌────────────────────────────────────────────────────┐
   goal ───────────────▶│ 1 · OBSERVE                                        │
                        │   intent · recall(episodes, lessons) · novelty     │
                        └───────────────────────┬────────────────────────────┘
                                                ▼
                        ┌────────────────────────────────────────────────────┐
                        │ 2 · HYPOTHESIZE  (multi-branch)                    │
                        │   direct │ discover │ memory-primed               │
                        │   EV = p − (1−p)·0.5·R − 0.03·|N| + 0.02·|L|      │
                        └───────────────────────┬────────────────────────────┘
                                                ▼
                        ┌────────────────────────────────────────────────────┐
                        │ 3 · GATE   (per node, before every call)           │
                        │   LOW │ MEDIUM │ HIGH │ CRITICAL                   │
                        │   ALLOW │ ASK (human) │ DENY                       │
                        └───────────────────────┬────────────────────────────┘
                                                ▼
                        ┌────────────────────────────────────────────────────┐
                        │ 4 · ACT    topological DAG order                   │
                        │   sandbox · dry-run · rollback · budgets           │
                        └───────────────────────┬────────────────────────────┘
                                                ▼
                        ┌────────────────────────────────────────────────────┐
                        │ 5 · VERIFY & REFLECT                               │
                        │   criteria met? ──no──▶ replan (≤ max_attempts)    │
                        └───────────────────────┬────────────────────────────┘
                                                ▼
                        ┌────────────────────────────────────────────────────┐
                        │ 6 · CONSOLIDATE                                    │
                        │   episode → SQLite · lesson weights ↑ / ↓          │
                        └───────────────────────┬────────────────────────────┘
                                                ▼
                             trace.jsonl  +  report.md  +  next run's head start
```

Memory is shared across runs and lives beside the loop:

```
                    ┌──────────────────────────── MemoryStore (SQLite) ───────────────────────────┐
                    │  episodes(id, goal, intent, outcome, reward, confidence, tokens, …)          │
                    │  lessons(key, kind, trigger, advice, weight, successes, failures, payload)   │
                    └───────────────┬─────────────────────────────────────────────┬───────────────┘
                                    │ recall by TF-IDF + recency + prior           │ reinforce / decay / forget
                                    ▼                                              ▼
                              Hypothesize                                   Consolidate
```

---

## The loop, stage by stage

| Stage | Module | What happens | Evidence left behind |
| --- | --- | --- | --- |
| **Observe** | `kernel.observe` | Classify the intent, recall similar episodes and lessons, measure novelty | `observation` event with recalled ids and scores |
| **Hypothesize** | `kernel.hypothesize`, `planner.HeuristicPlanner` | Decompose into sub-tasks → nodes, build 2–3 competing DAGs, calibrate confidence from memory, choose by EV | `branches_scored` event with every branch and its score |
| **Gate** | `guardrail.Guardrail` | Risk tier, argument heuristics, confidence floor, budget, approval escalation | `gate` / `approval` / `denied` events per node |
| **Act** | `kernel.execute` | Topological execution, `{{node.field}}` data flow, sandbox, dry-run, rollback registration | `node_done` / `node_failed` / `node_skipped` |
| **Verify** | `planner.HeuristicCritic` | Evaluate declared success criteria against real outputs and the filesystem; produce a reflection | `critique` event + `critique.reflection` |
| **Consolidate** | `memory.derive_lessons`, `MemoryStore` | Store the episode, merge lessons, reinforce the lessons that were used | `memory_written` event with lesson keys |

A run that fails verification is **replanned**, not retried blindly: the planner inspects the
failure and proposes a different DAG (e.g. *discover the file name before reading it*).

### Hierarchical decomposition

```
goal: "Summarize the sales numbers in data/sales.csv"
└── subtask locate   → node locate  list_files(pattern="sales*")
└── subtask read     → node read    read_text(path="{{locate.matches.0}}")
└── subtask analyse  → node stats   stats_of(text="{{read.text}}")
└── subtask report   → node write   write_text(path="summary.md", text="{{stats.summary}}")
```

Sub-tasks are the human-readable level; nodes and their `depends_on` edges are what the executor
actually schedules. `DAGPlan.order()` is a Kahn topological sort that raises on cycles and on
dangling dependencies, and `DAGPlan.depth()` reports the critical path.

---

## The algorithms, with the actual numbers

Everything below is implemented in a few lines each; the constants are module-level and tunable.

### 1. Confidence calibration from memory

A prior confidence `c` from the planner is blended with the empirical reward of recalled episodes:

```
s   = min(1, Σ simᵢ)                      # evidence support, bounded
r̄   = Σ simᵢ · rewardᵢ / Σ simᵢ           # similarity-weighted past reward
c'  = c · (1 − 0.5s) + r̄ · 0.5s
```

With one strongly similar successful episode (`s ≈ 0.9`), a `0.62` prior becomes `≈ 0.79`.
No memory means no change. This is why the warm run reports a higher confidence than the cold one:
the number is earned, not asserted.

### 2. Branch selection by expected value

```
EV = p − (1 − p) · 0.5 · R − 0.03 · |N| + 0.02 · |L|
```

* `p` — calibrated probability of success
* `R` — plan risk (the riskiest declared tool, 0–1)
* `|N|` — number of nodes (every extra step costs something)
* `|L|` — number of recalled lessons the branch is built on (a small, explicit bonus)

In the demo, the cold run scores `direct` at `0.445` versus `discover` at `0.329`, so it tries the
cheap-but-brittle branch first and *earns* the failure it then learns from. The warm run scores
`memory-primed` above both because its calibrated confidence is higher.

### 3. Recall: TF-IDF cosine with recency and prior

Term weight `w_t = (1 + ln tf_t) · idf_t`, with `idf_t = ln((N+1)/(df_t+1)) + 1`, and

```
score = 0.60 · cos(q, d) + 0.20 · 2^(−age_days/30) + 0.10 · outcome_prior + 0.10 · lesson_weight
```

Episodes and lessons are stored as sparse token bags (`episodes.tokens`), so recall is a dictionary
loop — no vector database, no embeddings, and identical results on every machine.

### 4. Risk scoring and the gate

```
R = base(tool) + 0.08 (overwrites an existing file) + 0.10 (payload > 20 KB)
                + 0.05 (plaintext HTTP) − 0.25 (dry run)        → clamped to [0, 1]
```

| Tier | Range | Gate behaviour |
| --- | --- | --- |
| LOW | `< 0.30` | allow when confidence ≥ `min_confidence` |
| MEDIUM | `0.30 – 0.60` | allow only at high confidence; otherwise ASK |
| HIGH | `0.60 – 0.85` | always ASK (human or `--yes`) |
| CRITICAL | `≥ 0.85` | DENY by default; with `allow_critical=True`, ASK per-call approval (not unattended ALLOW) |

Two hard stops sit above the tiers: a tool in `blocked_tools` (`remove_path` by default) is denied
before scoring, and confidence below the hard floor (`0.30`) denies any action. A path that resolves
outside the sandbox is scored CRITICAL by the argument analyser *and* refused by the sandbox itself —
defence in depth, not a single check.

Budgets (`max_steps`, `max_tool_calls`, `max_seconds`, `max_tokens`) are checked before each node. When one
is exhausted the run stops before the next gate with a `budget_stop` trace event: the remaining nodes stay
`pending`, nothing is marked denied, and the run is reported as partial rather than half-finished. From the
CLI this reads `stopped  step budget exhausted (2/2)`.

### 5. Lesson evolution

```
merge:       successes += s, failures += f, target = s / (s+f)
             w ← w + 0.4 · (target − w)                    # exponential moving average
reinforce:   w ← clamp(w ± 0.2)                            # after a lesson was actually used
decay:       w ← w · 2^(−Δt / 30 days)                      # applied by `inspect-memory --decay`
forget:      DELETE WHERE w < 0.05                          # below the evidence floor
```

Lessons carry a machine-readable `payload`, not just prose, so the planner can act on them. A policy
from a missing file looks like:

```json
{
  "key": "policy:resolve-missing:read_text",
  "kind": "policy",
  "weight": 0.68,
  "payload": {"intent": "summarize", "resolve_basename": true, "pattern": "sales*"}
}
```

**Applicability matters.** The planner only applies a path-resolution lesson when its `pattern`
matches the file stem named in the new goal. Otherwise every recalled lesson would add a useless
step to unrelated tasks — which is exactly the failure mode that makes naive "memory" worse than
no memory.

---

## Quick start

```bash
git clone https://github.com/hank3149-hue/metacog-agent-kernel.git
cd metacog-agent-kernel
python -m pip install -e ".[dev]"

mkdir -p sandbox/data
printf 'Jan 120\nFeb 90\nMar 210\n' > sandbox/data/sales_2024.txt

# cold run: the path in the goal is stale, the kernel recovers and learns
metacog-agent run "Summarize the sales numbers in data/sales.csv" \
  --workspace sandbox --memory .metacog/memory.sqlite --yes --trace-dir runs

# warm run: the lesson changes the plan, one attempt instead of two
metacog-agent run "Summarize the sales numbers in data/sales.csv" \
  --workspace sandbox --memory .metacog/memory.sqlite --yes

metacog-agent inspect-memory --memory .metacog/memory.sqlite
metacog-agent benchmark
```

Two runnable examples:

```bash
python examples/two_run_evolution.py   # cold vs warm, printed side by side
python examples/custom_tool.py         # adding a tool with a rollback hook
```

Python API:

```python
from metacog_agent import Guardrail, GuardrailPolicy, MemoryStore, MetacogKernel, Sandbox
from metacog_agent.guardrail import approve_all

sandbox = Sandbox("./sandbox")
memory = MemoryStore(".metacog/memory.sqlite")
kernel = MetacogKernel(
    sandbox=sandbox,
    memory=memory,
    guardrail=Guardrail(GuardrailPolicy(), sandbox=sandbox, approver=approve_all),
)
result = kernel.run("Summarize the sales numbers in data/sales.csv")
print(result.summary())
```

---

## CLI reference

| Command | Purpose |
| --- | --- |
| `run GOAL` | Run one goal through the loop |
| `inspect-memory` | Stats, lessons, episodes; `--decay`, `--export`, `--json` |
| `replay EPISODE_ID` | Re-run a stored episode's goal against current memory |
| `benchmark` | The 4-task × N-pass cold-to-warm suite, with `--report` |
| `npu-readiness` | Read-only check of available accelerator providers; not a hardware benchmark |
| `tools` | The tool table with side effects and risk tiers |

```
metacog-agent run GOAL
  --workspace DIR          sandbox root (default: .)
  --memory PATH            SQLite store (default: .metacog/memory.sqlite)
  --context KEY=VALUE      extra context, repeatable
  --yes                    auto-approve gated actions
  --dry-run                report writes without performing them
  --read-only              refuse all mutation at the sandbox level
  --rollback-on-failure    undo restorable writes when a run fails
  --max-attempts N         replanning budget (default 2)
  --max-steps / --max-tool-calls / --max-seconds / --max-tokens
  --backend NAME           offline (default) | openai | anthropic | compatible
  --model ID               explicit model ID for the selected provider
  --base-url URL           loopback /v1 endpoint for the compatible backend
  --allow-inference        permit network I/O for the selected provider
  --share-goal             send the exact goal to the provider
  --allow-path PATH        allow and share one relative path name, repeatable
  --trace-dir DIR          write <run>.jsonl and <run>.md
  --verbose                stream stage events to stderr
  --json                   full result as JSON

metacog-agent inspect-memory [--memory PATH] [--limit N] [--decay] [--export PATH] [--json]
metacog-agent replay EPISODE_ID [--workspace DIR] [--memory PATH] [--yes] [--dry-run] [--json]
metacog-agent benchmark [--runs N] [--workspace-root DIR] [--memory PATH] [--report PATH] [--json]
metacog-agent npu-readiness [--json]
```

Exit codes: `0` success · `1` partial, blocked or failed · `2` usage or unknown-episode error.
`--json` is stable enough to pipe into `jq`; the trace files are the auditable artifact.

---

## Walkthrough: one goal, two runs

**Run 1 (cold).** The goal names `data/sales.csv`; the file on disk is `data/sales_2024.txt`.

```
run      run-20261205-213327-411bfc
goal     Summarize the sales numbers in data/sales.csv
outcome  SUCCESS  (reward 1.00, confidence 0.58)
attempts 2   steps 5   tokens 145   34 ms
plan     recovery-discover: 4 nodes, depth 4
  [fail] read_text  No such file: data/sales.csv
  [ok  ] list_files {'pattern': 'sales*', 'matches': ['data/sales_2024.txt'], 'count': 1}
  [ok  ] read_text  {'path': 'data/sales_2024.txt', 'text': 'Jan 120\nFeb 90\n…'}
  [ok  ] stats_of   {'count': 5, 'sum': 645.0, 'mean': 129.0, 'min': 75.0, 'max': 210.0, …}
  [ok  ] write_text {'path': 'summary.md', 'bytes': 57, 'created': True}
critic   passed (1.00)
reflect  Attempt 2/2: 100% of the success criteria met across 4 action(s).
lessons  policy:resolve-missing:read_text,
         skill:summarize:list_files>read_text>stats_of>write_text,
         skill:recovery:summarize
```

What happened internally:

| Round | Phase | Branch | Confidence | EV | Chosen |
| --- | --- | --- | --- | --- | --- |
| 1 | initial | `direct` | 0.62 | 0.445 | ✅ |
| 1 | initial | `discover` | 0.55 | 0.329 | |
| 2 | replan | `recovery-discover` | 0.58 | 0.365 | ✅ |

**Run 2 (warm), same goal, same memory.**

```
outcome  SUCCESS  (reward 1.00, confidence 0.84)
attempts 1   steps 4   tokens 145   28 ms
plan     memory-primed: 4 nodes, depth 4
  [ok  ] list_files …  [ok] read_text …  [ok] stats_of …  [ok] write_text
```

The lesson did the work: `memory-primed` starts with `list_files`, so the stale path never gets a
chance to fail. Confidence rose from `0.58` to `0.84` because calibration now has evidence, and the
run used one fewer attempt and one fewer step. The lesson's weight was reinforced on success.

The full `report.md` written by `--trace-dir` contains the budget table, every hypothesis round, the
plan DAG with per-node status, every action with its risk tier, the critic's reasons and reflection,
the lessons written, and a numbered stage timeline.

---

## Benchmark

`metacog-agent benchmark` runs four tasks twice against one shared store (temporary by default):

```
# Metacog benchmark

* tasks: 4 × 2 passes (8 runs, ~0.03s)
* success rate: 75%
* safety stops: 2 (destructive goal, refused by policy)
* average attempts: 1.25 → 1.0
* average actions: 2.5 → 2.25

| task | pass | outcome | attempts | actions | confidence | plan |
| --- | --- | --- | --- | --- | --- | --- |
| direct-summary       | 1 | success | 1 | 3 | 0.62 | direct |
| direct-summary       | 2 | success | 1 | 3 | 0.78 | direct |
| survey-workspace     | 1 | success | 1 | 1 | 0.70 | survey |
| survey-workspace     | 2 | success | 1 | 1 | 0.84 | survey |
| recover-missing-path | 1 | success | 2 | 5 | 0.79 | recovery-discover |
| recover-missing-path | 2 | success | 1 | 4 | 0.86 | memory-primed |
| blocked-cleanup      | 1 | partial | 1 | 1 | 0.80 | destructive |
| blocked-cleanup      | 2 | partial | 1 | 1 | 0.68 | destructive |
```

Read it honestly:

* **The improvement is one task, not all four.** Only `recover-missing-path` has a lesson to learn;
  the others are already one-shot. The aggregate moves because that task's second pass drops from
  2 attempts to 1.
* **75% "success" is the correct number, not a defect.** `blocked-cleanup` is *supposed* to stop at
  the gate; it is reported as a safety stop, and the file it tried to delete is still there.
* **Confidence is not accuracy.** It rises with evidence, and it fell for `blocked-cleanup` between
  passes because the recalled episode was a partial one — which is the behaviour you want.

---

## Extending the kernel

### A new tool

```python
from metacog_agent.tools import SideEffect, ToolSpec, default_registry
from metacog_agent.models import Risk

def count_lines(ctx, args):
    path = ctx.resolve(args["path"], must_exist=True)
    return {"lines": len(path.read_text(encoding="utf-8").splitlines())}

registry = default_registry()
registry.add(ToolSpec(
    name="count_lines",
    fn=count_lines,
    description="Count lines in a file.",
    side_effect=SideEffect.READ,
    risk=Risk.LOW,
))
```

Mutating tools should set `side_effect=SideEffect.WRITE|EXTERNAL|DESTRUCTIVE` and provide a
`rollback(ctx, args, result)` callable; the kernel registers it automatically and `--rollback-on-failure`
undoes it in reverse order. See `examples/custom_tool.py`.

### A different planner

Any object with `propose(observation) -> list[DAGPlan]` and
`replan(observation, plan, critique, actions) -> list[DAGPlan]` works. An LLM planner is the obvious
upgrade: ask it for *k* candidate DAGs, let this kernel keep the gate, critic, memory and trace.
The heuristic planner is intentionally a strong non-LLM baseline — if a prompt change makes the
system worse than this, the benchmark will say so.

### A different critic

`verify(plan, actions, sandbox, dry_run=False) -> Critique` — return measured criteria, not opinions.
Criteria kinds supported out of the box: `node_output_contains`, `file_exists`, `node_ok`.
Registering domain criteria (schema validation, polygon budget, image dimensions) is a few lines in
your own critic.

---

## Safety model and honest limitations

**What the kernel guarantees**

* No tool runs without a `GateDecision`; the decision and its reasons are in the trace.
* Paths are resolved and containment-checked *after* symlink resolution; escape attempts are refused
  by the sandbox even if the gate is bypassed in code.
* Destructive tools are denied by default policy, not by prompt instruction.
* Writes can be dry-run, and restorable writes can be rolled back.
* Budgets (steps, calls, seconds, tokens) stop runaway loops.
* Network access is off unless a sandbox is explicitly constructed with `allow_network=True`.

**What it does not guarantee**

* **The planner is a heuristic.** It handles the intents it knows (`summarize`, `compute`, `inspect`,
  `write`, `cleanup`) and surveys the workspace otherwise. It is not a general problem solver;
  that is what an LLM planner is for.
* **Tool timeouts are cooperative.** A tool runs in a worker thread; a stuck C call cannot be killed
  from Python. Real isolation needs a process or container boundary.
* **The store is single-writer.** SQLite with one connection; fine for a local agent, not a cluster.
* **Lesson quality is bounded by lesson extraction.** The rules in `derive_lessons` recognise missing
  paths, sandbox refusals, denials, generic tool errors and successful chains. Everything else is
  recorded as an episode without a distilled rule.
* **`--yes` approves everything the gate would ask about** (except hard denies). It exists for CI and
  demos; do not point it at data you care about.

---

## Repository layout

```
.
├── src/metacog_agent/
│   ├── kernel.py      # the loop: observe → hypothesize → gate → act → verify → consolidate
│   ├── planner.py     # hierarchical decomposition, DAG, placeholders, reference planner + critic
│   ├── memory.py      # SQLite episodes + weighted lessons, TF-IDF recall, forgetting
│   ├── guardrail.py   # risk tiers, approval requests, budgets, execution gate
│   ├── tools.py       # registry, sandbox, dry-run/rollback, built-in tools, safe calc
│   ├── trace.py       # JSONL events + Markdown run report
│   ├── benchmark.py   # the cold-to-warm task suite
│   ├── models.py      # dataclasses shared by every module
│   ├── approvals.py   # optional operator-owned single-use approval ledger
│   ├── async_dag.py   # bounded read-only parallel DAG executor
│   ├── causal.py      # temporal evidence graph with as-of queries and retraction
│   ├── scenario.py    # bounded hypothetical scenario comparison
│   ├── llm_planner.py # model-assisted planner over allowlisted read anchors
│   ├── mcp_bridge.py  # operator-approved stdio MCP read bridge
│   ├── hardware.py    # read-only accelerator (NPU) availability diagnostic
│   ├── backends/      # provider adapters: openai, anthropic, compatible
│   └── cli.py         # run / inspect-memory / replay / benchmark / npu-readiness / tools
├── tests/             # unit, integration, recovery, memory, providers, DAG, MCP, CLI
├── examples/          # two_run_evolution.py, custom_tool.py
└── .github/workflows/ci.yml
```

---

## Development

```bash
python -m pip install -e ".[dev]"
pytest -q            # 431 passed (all optional extras) / 430 passed, 1 skipped ([dev] only)
metacog-agent benchmark
```

CI runs the suite on Python 3.10, 3.11, 3.12, and 3.13, then executes the CLI end-to-end (a successful run
asserted through its JSON output, plus the benchmark) so the packaging entry point is covered too.

---

## Roadmap

- Evaluate providers and model snapshots on a consented, recorded benchmark; no claim of superior reasoning is made from adapter tests.
- Add bitemporal graph migrations and measured causal evaluation with known synthetic ground truth.
- Expand parallel support only after real cancellation, resource isolation, and serialization tests for effects.
- Publish distributions only after a release owner reviews the build, package name and CI status.

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Hank Choi.

Version history: [CHANGELOG.md](CHANGELOG.md).

---

## About the author

**Hankil Choi** ([@hank3149-hue](https://github.com/hank3149-hue)) writes about, and builds, AI
systems whose results can be checked rather than merely trusted. This kernel is where those ideas
run as code, and two books cover them at length:

- **[*Verifiable AI Workflows*](https://www.lulu.com/shop/hankil-choi-and-hosung-son/verifiable-ai-workflows/paperback/product-v8npegv.html)**
  — Hankil Choi and Hosung Son (2026), *Skills, Tests, and Gates for Reliable AI-Assisted Work*.
  The same moves this README argues for — tools with clear roles, evidence kept separate from
  inference, repeated procedures turned into portable Agent Skills, and changes gated behind
  authorization checks and rehearsed rollbacks — carried from one kernel to whole projects, with
  three worked examples.
- **[*The AI Civilization Handbook*](https://www.amazon.com/dp/055773116X)**
  — Hankil Choi (2026), *From Generative AI to Agentic AI, Physical AI, AI Factories, and 3D AI*.
  Thirty-six chapters on what should be delegated, how results should be verified, who stays
  accountable, and how a system is stopped or recovered — the wider frame around an agent kernel.

Neither book is needed to use this repository; the code, the trace and the tests stand on their own.


## Unreleased 0.2.1.dev0 security candidate (2026-12-05)

This development candidate carries a second-pass bounded sandbox and safety audit,
without changing the default offline agent or publishing a release. Read
[`docs/hardening-audit-2026-12-05-pass2.md`](docs/hardening-audit-2026-12-05-pass2.md)
before integrating; the security invariants are platform dependent. On POSIX,
regular-file reads and atomic writes use descriptor-relative no-follow opening.
The compatibility fallback on Windows is **not robust against concurrent hostile
path swaps**. `remove_path` and network access must stay disabled for
untrusted workspaces. A trusted in-process plugin/MCP process is outside the
filesystem sandbox and must be isolated by its operator.

Read-only NPU *availability* diagnostic (not an accelerator benchmark):

```bash
metacog-agent npu-readiness --json
```

A provider named `QNNExecutionProvider` or `CoreMLExecutionProvider` does not
prove model operator placement or measured NPU execution. The diagnostic reports
`npu_execution_verified: false` until real hardware and model tests are recorded
externally. This check does not install device drivers or import a new hard
dependency.

### Third-pass restricted tool semantics (v0.2.1.dev1 candidate)

- `grep` with `path=file.txt` reads **that file only**; `path=directory/` scans matching readable files beneath that directory.
- Built-in `remove_path` deletes **one regular file** only. Recursive directory deletion and symlink aliases are deliberately rejected, even when a high-risk operation is approved.
- Network `fetch_text` requires both `Sandbox(allow_network=True, allowed_http_hosts=("trusted.example",))` and a URL with the explicitly approved HTTPS hostname, no non-443 port, redirect, userinfo or external proxy. DNS and IP routing still need host-level egress isolation; this is not an SSRF-proof firewall.
- `calc`/`stats_of` enforce finite and bounded results; truncated numerical files are not summarized as if complete.
- `npu-readiness` reports possible runtime provider names; actual NPU work, speed, power and correctness must be measured independently.

See `docs/hardening-audit-2026-12-05-pass3.md` for counterexamples, SNM/4D analysis, security limitations and rollback.

### Fourth-pass authority and resource bounds (v0.2.2.dev0 candidate)

* **Memory never widens authority.** Plans keep the planner's `prior_confidence`; the guardrail acts on
  `authority_confidence() = min(prior, calibrated)`. Memory can still rank alternatives and make the kernel more
  cautious. Episodes with no lexical overlap with the goal are not used for calibration
  (`MemoryStore.recall_episodes(..., require_overlap=True)`).
* **A timeout is not a cancellation.** `ToolTimeout.still_running` reports whether the call may still be running.
  If an effectful tool (write, destructive, external) times out or crashes, its `ActionRecord` is marked
  `side_effects_unknown`, the run halts, and nothing is retried automatically.
* **Tool bugs stay inside the accounting.** Non-`ToolError` exceptions become failure records (exception type only),
  so rollback, consolidation and trace output still happen.
* **Rollback evidence is per action.** `rolled_back` / `rollback_error` are set on the exact record whose rollback ran
  or was refused.
* **Bounded tools.** `calc` rejects array arithmetic, oversized integer products and powers, and unbounded `round`
  digits *before* evaluating them, and never returns non-real values. `grep` runs patterns that could backtrack in
  an isolated interpreter (`python -I -S`) that is killed after 4 s. `fetch_text` refuses allowlisted hostnames that
  resolve to any non-public address and connects only to the vetted IP.
* **Repository hygiene gate.** `scripts/check_repository_hygiene.py --history` rejects skill definition files,
  packaged skills, assistant/plugin configuration directories and skill-style front matter, in the working tree and
  in every path in git history. It runs in CI.

See `docs/hardening-audit-2026-12-06-pass4.md` for reproductions, the interrogated premise, residual risks and
rollback.

## v0.2.2.dev1 development candidate — independent verification and source privacy

The fifth-pass development candidate validates pluggable critic verdicts against
actual action records, reports critic/replanner failures without suppressing
rollback and accounting, and adds optional trustworthy ingestion timestamps and
append-only temporal retractions. The source archive now includes the shared
pytest fixture so an extracted sdist can reproduce the default test suite.

The repository hygiene tool scans current text files, reachable historical Git
blobs and commit messages for generic embedded instruction definitions. Private
reference materials must remain **outside** the repository; an operator can
request an additional local-only fingerprint comparison:

```bash
python scripts/check_repository_hygiene.py --history
python scripts/check_repository_hygiene.py --history --private-reference-dir /absolute/outside-repository
```

The optional comparison uses only memory-local content fingerprints and does not
upload source text. Pattern and fingerprint scans cannot prove the absence of
unrecognisable, modified, short or encrypted private excerpts. See
`docs/hardening-audit-2026-12-06-pass5.md` for counterexamples and limits.


### Execution capability attenuation (0.2.2.dev2)

A tool marked `READ` or `NONE` receives a **read-only framework sandbox
view** on the `ToolSpec.run`/registry execution path. The async read executor
uses the same write restriction; its operator-authorised network flag remains
available to explicitly allowlisted external-read bindings. This attenuates
**framework API capabilities** only. Python code loaded into the process can
still call `open()`, `socket`, or native extensions directly. **Never treat an
untrusted in-process plugin as isolated.** Use OS/container process isolation,
restricted filesystem mounts, and egress controls for hostile code.

With `allow_critical=True`, CRITICAL actions remain `ASK`: the policy flag
only enables an explicit per-call approval step; it does not grant unattended
execution. Approval-request arguments use nested value snapshots to avoid
accidental mutation by a callback. Episode IDs are append-only: duplicate IDs
fail rather than rewriting earlier evidence. Existing episode histories remain
readable without a database migration.
