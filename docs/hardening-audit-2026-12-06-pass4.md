# metacog-agent-kernel 0.2.2.dev0 — fourth-pass adversarial audit

**Audit date:** 2026-12-06 (Asia/Seoul). **Baseline:** `main` at `0225ef2838592884934fcb2dcfe4e89ff66ace4d`
(`0.2.1.dev1`), identical to the 2026-12-05 release point; no upstream drift. **Candidate:** `0.2.2.dev0`
(unreleased). Baseline reproduced locally before any edit: CPython 3.13.18, `315 passed, 1 skipped`.

## 1. Interrogated premise

**Premise (implicit in every previous pass):** *the trust boundary runs between the model and the kernel — once model
output can no longer reach authority, the values the kernel computes for itself (confidence, success verdicts,
memory) are neutral inputs to an independent guardrail.*

**Counterexample question:** with every model backend disabled, a planner proposes a medium-risk write at confidence
0.40, which the guardrail correctly turns into ASK and the default approver refuses. Four earlier episodes about
*"inspect the zebra photographs"* — zero shared words, nothing to do with writing — are now in memory. Who decides
whether the write runs?

**Answer (measured on the baseline):** memory does. `RecallWeights.score` adds a recency term and a reward term that
do not depend on the query, so each unrelated episode scores 0.4. `MetacogKernel._calibrate` treats those scores as
evidence, lifts the plan to 0.70, and the guardrail returns ALLOW: the file is written with no approval
(probe P-06). The guardrail was independent of the *model*, but not of the kernel's own history, and that history is
produced by the same loop whose actions it authorises. Calibration is an epistemic estimate; it was being used as a
permission.

**Repair principle:** memory may *rank* candidates and may make the kernel *more* cautious, but it can never widen
authority. `DAGPlan.prior_confidence` records the planner's claim before calibration; the guardrail receives
`authority_confidence() = min(prior, calibrated)`. Zero-overlap episodes are excluded from calibration altogether.

## 2. Findings (all reproduced on the unmodified baseline before fixing)

Probe log: every finding below was triggered by a standalone script against `0225ef2` before the patch, then re-run
after it. The regression file `tests/test_security_fourth_pass.py` was also executed against the baseline sources:
**42 tests failed there and pass now**. The others (13 compatibility checks plus 3 integer pre-check
equivalence cases) pass on both versions, because those guard against regressions rather than prove a defect. The
catastrophic-regex test was excluded from the baseline run because the baseline never terminates on it.

| ID | Sev. | Baseline counterexample (measured) | Root cause | Fix |
| --- | --- | --- | --- | --- |
| P4-06 | **P1** | 4 unrelated successful episodes: confidence 0.40 → 0.70, ASK → ALLOW, file written without approval | Query-independent recall terms + calibrated confidence used as authority | `authority_confidence()` = min(prior, calibrated); `recall_episodes(require_overlap=True)` in the kernel; replan and async reader derive from authority |
| P4-07 | **P1** | Write tool times out at 0.1 s, keeps running, kernel re-plans and calls it again: **2 debits** | A thread timeout was reported as a failure as if the effect had not happened | `ToolTimeout.still_running`; effectful timeout or crash ⇒ `side_effects_unknown=True`, run halts, no retry |
| P4-04 | **P1** | Tool raising `RuntimeError` escapes `kernel.run`: earlier write not rolled back, no episode, no trace | `execute` caught only `ToolError` | Any `Exception` becomes a failure record (type name only, no message echo); rollback and consolidation run |
| P4-05 | P2 | Two writes, one rollback refused (third-party edit): **both** reported `rolled_back=True` | Rollback marks matched by tool *name* | Pending undo carries its `ActionRecord`; per-record `rolled_back` / `rollback_error` |
| P4-08 | P2 | `grep("(a+)+$")` on 29 bytes: tool "times out" at 0.5 s, process still burning CPU after 12 s | `re.search` cannot be interrupted; worker thread blocks interpreter exit | Patterns without backtracking choice points run in-process (O(n·m)); all others run in `python -I -S` with a 4 s kill deadline; 16 MB scan cap |
| P4-01 | P2 | `calc("[0]*10**7")` allocates **80 MB** before the 128-element check | Size checked only after evaluation | Arithmetic operands must be real numbers; arrays only as function arguments/result |
| P4-02 | P2 | `calc("round(7, -10**6)")` builds a 3.3 M-bit intermediate (budget 2048 bits); cost grows without bound | `int.__round__` computes `10**-ndigits` | `round` digits bounded to [-64, 64]; Mult/Pow integer cost pre-checked |
| P4-03 | P2 | `calc("(-8)**0.5")` returns a `complex`; `calc("min()")` raises raw `TypeError` | No result-type invariant; `TypeError` not mapped | Non-real results rejected; `TypeError` → `ToolError` |
| P4-09 | P2 | With network enabled, an allowlisted name resolving to `127.0.0.1` is dialled | Allowlist bound the *name*, not the destination | Resolve once; **every** answer must be global unicast (IPv4-mapped unwrapped); connect to the vetted IP, SNI/cert still bound to the hostname; total wall-clock deadline |
| P4-10 | P3 | `remove_path` described as "Delete a file or directory" though directories were removed from its capability in pass 3 | Declared capability drifted from implementation | Description corrected and tested |

### Self-attack on this patch

* **Laundering through re-planning.** After the P4-06 fix, `HeuristicPlanner.replan` still derived the replacement
  plan's confidence from the *calibrated* score (`plan.confidence - 0.15`), which then became the new plan's prior.
  Fixed to derive from `authority_confidence()`; regression `test_replan_derives_from_authority_not_calibrated_score`.
* **Second gate path.** `execute_readonly_dag` gated on `plan.confidence`; it now uses `authority_confidence()`.
* **Isolated regex worker hostility.** A planted `json.py` plus `PYTHONPATH`/`PYTHONSTARTUP` in the caller's
  environment is ignored (`-I -S`, minimal environment, ASCII JSON over stdin/stdout); regression included.
* **Not fixed, stated plainly:** a *custom* planner can still compute a new proposal from a calibrated score it was
  shown. The kernel cannot know how a third-party planner derived its number. Lesson-derived confidence inside
  `HeuristicPlanner` (origin `memory`, 0.72) is likewise a planner claim, not kernel calibration.

## 3. Scenario network (qualitative; not incident probabilities)

```
untrusted/irrelevant history ──► recall blend (query-independent terms)
        │                               │
        ▼                               ▼
 calibrated confidence ──► [GATE: was authority] ──► unattended write ──► "success" episode
        ▲                         │ (now: min(prior, calibrated))                     │
        └──────────── reinforcement loop ◄────────────────────────────────────────────┘

effectful call ──► timeout ──► reported "failed" ──► re-plan ──► duplicate effect
                     │ (now: side_effects_unknown ⇒ halt; operator reconciles)

tool bug (non-ToolError) ──► exception escapes run ──► no rollback, no episode, no trace
                     │ (now: failure record; rollback + consolidation proceed)
```

| Trigger | Trust boundary crossed | Detection now | Containment | Residual |
| --- | --- | --- | --- | --- |
| Memory of other goals | history → authority | gate trace shows `authority_confidence` | memory can only lower authority | custom planners can still launder scores |
| Slow effectful tool | time → effect | `side_effects_unknown` on the record, `unknown_effect_stop` event | halt, no retry | thread still finishes its effect; reconciliation is manual |
| Tool exception | tool code → kernel control flow | `unexpected <Type> raised by tool` | normal failure accounting | exceptions from planner/critic still propagate |
| Hostile regex | data → CPU | deadline error | process kill | spawn cost ~20 ms per non-linear search |
| DNS answer | name → network location | `non-public address` refusal before dial | vetted-IP connection | a public but attacker-owned IP behind a trusted name is out of scope |

## 4. Four-dimensional ontology check

* **Structure.** New explicit entities: *prior confidence* (planner claim), *authority confidence* (gate input),
  *side-effect state* (known / unknown), *rollback outcome* (done / refused with reason) on each `ActionRecord`.
* **Time.** A timeout is an observation at the deadline, not a statement about completion; `still_running` records
  which it was. Rollback compares content hashes at rollback time and refuses if a third party changed the file.
* **Perspective.** The planner (claim), memory (ranking), guardrail (authority), executor (what ran), critic
  (verdict) and operator (reconciliation) are now distinguishable in the trace instead of collapsed into one
  `confidence` and one `rolled_back` flag.
* **Direction / verification.** Backward trace from an effect: action record → gate decision (with authority
  confidence) → plan prior → planner. Backward trace from a rollback claim now lands on exactly one record.
* **Still open:** the temporal evidence graph accepts writer-supplied `recorded_at` and defaults it to event time,
  so backfilled facts can leak into historical `as_of` queries unless `require_recorded_at=True`. There is no
  retraction record. Both are documented next steps, not changed here.

## 5. NPU status

No change in evidence level. `npu-readiness` still reports `evidence_level: none` on this host (no ONNX Runtime,
no accelerator provider). No NPU model was run, and no latency, throughput or energy figures are claimed. The
regex worker and the calculator bounds are CPU-side and independent of any accelerator path.

## 6. Verification record (this candidate)

| Check | Result |
| --- | --- |
| Baseline `main` 0225ef2, CPython 3.13.18 | 315 passed, 1 skipped |
| Candidate, CPython 3.13.18 (plain / offline guard / pytest-socket) | 391 passed, 1 skipped (each) |
| Candidate, CPython 3.10.20 / 3.11 / 3.12 offline (pytest-socket) | 391 passed, 1 skipped (each) |
| Candidate, CPython 3.13 all extras incl. MCP stdio | 392 passed |
| `pip check` (all extras) | compatible |
| Benchmark baseline vs candidate (same host) | identical: 4 tasks, 8 passes, 2 blocked, attempts 1.25 → 1.0 |
| `build` + `twine check --strict` | PASSED (wheel, sdist) |
| Clean wheel venv: `--version`, read-only `run`, `benchmark`, isolated grep | OK |
| Repository hygiene (tree + full history) | clean |

Remote CI results are recorded in the project [changelog](../CHANGELOG.md), never inferred from local runs.

## 7. Rollback

Revert the change with `git revert -m 1 <merge>` in a new commit; public history is not rewritten. No SQLite
migration was introduced (`recall_episodes(require_overlap=...)` is an additive keyword; new record fields are
additive JSON keys). Persistent memory files need no change. After reverting, re-run the offline suite.
