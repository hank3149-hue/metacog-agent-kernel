# Changelog

All notable changes to `metacog-agent-kernel` are recorded here. The `0.2.x` and `0.3.x` versions are
development versions: they are installable from source but are not published releases. Test counts
are from the environment named in each entry and were reproduced with the repository's own suite.

## 0.3.0.dev0 — 2026-12-09

Evidence-first append-only ledger, idempotency gating, and scoped evolutionary promotion.

### Added

- `ledger.py`: tamper-evident append-only SQLite `EvidenceLedger` with SHA-256 hash chaining,
  `BEFORE UPDATE`/`BEFORE DELETE` abort triggers, canonical JSON encoding, strict JSON validation
  (rejecting duplicate keys and NaN/Infinity), symlink/traversal guards, `operation_key`
  idempotency/conflict detection, `effect_unknown` pending-run blocking and operator reconciliation,
  deterministic `derive_state()` (`passed`, `failed`, `unknown`, `unverified`, `stale`, `blocked`,
  plus `human_pending` for `human_verifiable`/`mixed` acceptance), and memory-verified `backup`/`restore`.
- `evolution.py`: `EvolutionCandidate`, `PromotionGate` (separating local proposal from `domain`
  multi-run evidence and blocking self-promotion to `core` without explicit human approval and
  multi-domain evidence), `OverlayPolicy` / `compose_overlays` (detecting rule/eval conflicts and
  restriction relaxation instead of last-write-wins overrides), and `derive_candidate_from_run()`.
- `kernel.py` & `cli.py`: optional `ledger_path`, `acceptance_class`, `auto_propose_evolution`,
  `operation_key`, `target_paths`, `derived_state`, plus `metacog-agent ledger` (`verify`, `status`,
  `reconcile`, `invalidate`, `backup`, `restore`) and `metacog-agent evolve list` subcommands.

### Compatibility

- Zero runtime dependencies preserved (pure Python standard library).
- All new `KernelConfig` and `MetacogKernel.run` ledger/evolution features are opt-in; existing
  default behavior is unchanged.

## 0.2.2.dev3 — 2026-12-06

Concurrency-safe memory and exact-action approvals.

### Added

- `approvals.py`: an optional, operator-owned SQLite `ApprovalLedger` that issues single-use grants
  bound to an exact action fingerprint, an authenticated actor and an expiry time. Grants are
  consumed atomically and cannot be replayed across processes. The ledger is a capability the host
  may supply through `Guardrail(approver=ledger.bind(actor, token))`; it does not authenticate the
  operator, so issuance belongs in a separate trusted service.

### Fixed

- `memory.py`: lesson merge and reinforcement now run inside `BEGIN IMMEDIATE` transactions with a
  per-connection reentrant lock and a 20 s busy timeout. Four connections that previously recorded
  46 and 47 of 181 expected reinforcements now record all 181.
- Reinforce and decay inputs are validated fail-closed: non-finite, negative or ill-typed weights and
  counts, and a zero or NaN half-life, are rejected before persistence.
- `decay()` covers every stored lesson through bounded keyset pages instead of only the first
  display page of 200.
- Schema version rows are checked on open and initialized under writer serialization, so concurrent
  first opens cannot create conflicting version rows.
- `kernel.py`: an approver that raises now becomes a denied approval with the exception type in the
  trace, instead of escaping `execute` before failure accounting and rollback.

### Compatibility and limits

- Additive schema and API changes; no migration of existing memory databases is required.
- The Boolean `approve_all` callback remains for tests and controlled demos and is not an
  authentication mechanism.
- The ledger cannot verify actor identity by itself, and in-process Python can still bypass library
  contracts; process isolation and egress control remain host responsibilities.

### Validation

- Baseline `0.2.2.dev2`: 411 passed, 1 skipped.
- Candidate: 430 passed, 1 skipped with `[dev]` extras; 431 passed with every optional extra
  (`mcp`, `openai`, `anthropic`); socket-blocked run identical. Python 3.13.5.
- New regressions: `tests/test_seventh_pass.py`. CI on the merged commit: 8 of 8 jobs passed.

## 0.2.2.dev2 — 2026-12-06

Execution-capability attenuation and provenance hardening.

### Fixed

- A tool marked `READ` or `NONE` receives a read-only view of the framework sandbox on the
  `ToolSpec.run` and registry path, so a mislabelled callback can no longer write through the
  workspace sandbox it was handed. The async read executor applies the same restriction while
  keeping operator-authorised network access for explicitly allowlisted MCP external reads.
- Approval requests deep-snapshot nested arguments, so a callback that mutates the request cannot
  change what the tool later executes.
- `allow_critical=True` enables an explicit per-call `ASK`, not an unattended `ALLOW`, for CRITICAL
  actions.
- Episode IDs are insert-only: a duplicate ID is an error instead of replacing earlier evidence.

### Compatibility and limits

- Existing episode histories remain readable without a migration; one asynchronous test that
  asserted sandbox object identity now asserts the stronger write-denied capability.
- This attenuates the framework API only. Python loaded in the same process can still call `open()`,
  sockets or native extensions directly, so untrusted plugins require OS or container isolation.

### Validation

- Baseline: 405 passed, 1 skipped. Candidate: 411 passed, 1 skipped, in ordinary and socket-blocked
  runs and from an extracted source archive.

## 0.2.2.dev1 — 2026-12-06

Independent evidence, source privacy and distribution reproducibility.

### Fixed

- The source distribution ships `tests/conftest.py`, so an extracted sdist reproduces the default
  suite. The earlier archive failed 19 fixture setups.
- `kernel.py` contains exceptions from a custom critic or replanner: the run halts, rolls back and
  consolidates the failure instead of leaving `kernel.run`. Forged success verdicts, non-boolean
  verdicts and non-finite critic scores are rejected against the actual action records.
- `causal.py` adds operator-clock-stamped `ingest_event`/`ingest_edge` and append-only,
  as-of-aware `retract_event`/`retract_edge`.
- `scripts/check_repository_hygiene.py` scans reachable historical blob content and commit messages,
  and can compare against a local-only private reference directory without uploading text.

### Limits

- Pattern and fingerprint scans cannot prove the absence of unrecognisable, paraphrased, encrypted
  or otherwise unseen private text. No history was rewritten.

### Validation

- Baseline sdist: 372 passed, 1 skipped, 19 errors. Baseline with the shared fixture: 391 passed.
- Candidate: 405 passed, 1 skipped locally, from an extracted sdist, and under the socket guard.

## 0.2.2.dev0 — 2026-12-06

Authority and resource bounds.

### Fixed

- Memory can no longer widen authority. Plans keep the planner's `prior_confidence` and the
  guardrail acts on `authority_confidence() = min(prior, calibrated)`; episodes with no lexical
  overlap with the goal are excluded from calibration. Replanning and the async reader derive from
  the same authority value.
- A tool timeout is reported as an observation, not a failure: `ToolTimeout.still_running` says
  whether the call may still run, and an effectful timeout or crash sets `side_effects_unknown` and
  halts the run without an automatic retry.
- Exceptions that are not `ToolError` become failure records, so rollback, consolidation and trace
  output still happen.
- Rollback evidence is per action: `rolled_back` / `rollback_error` are set on the exact record.
- `calc` rejects array arithmetic, oversized integer products and powers, and unbounded `round`
  digits before evaluating them. `grep` runs backtracking patterns in an isolated interpreter that
  is killed after 4 s. `fetch_text` refuses allowlisted names that resolve to non-public addresses
  and connects only to the vetted IP.
- `scripts/check_repository_hygiene.py` rejects skill definitions, packaged skills, assistant
  configuration directories and skill-style front matter in the working tree and in every path in
  git history; CI runs it.

### Validation

- Baseline: 315 passed, 1 skipped. Candidate: 391 passed, 1 skipped on Python 3.10–3.13 offline and
  392 passed with all extras; strict Twine check and a clean-wheel CLI run passed. Benchmark output
  unchanged.

## 0.2.1.dev1 — 2026-12-05

Third-pass restricted tool semantics.

- `grep` with `path=file.txt` reads that file only; with `path=directory/` it scans readable files
  beneath that directory.
- `remove_path` deletes one regular file. Recursive directory deletion and symlink aliases are
  rejected even under a CRITICAL approval.
- `fetch_text` requires an explicitly approved HTTPS hostname with no non-443 port, redirect,
  userinfo or external proxy, and an opted-in sandbox network flag. DNS and IP routing still need
  host-level egress isolation.
- `calc` and `stats_of` enforce finite, bounded results and complete-file reads.
- `npu-readiness` reports provider availability only; it never asserts NPU execution.
- Fixed the CI test dependency contract by adding `jsonschema` to the `[dev]` extra: minimal jobs
  failed while all-extras jobs passed, because an MCP contract test validated a schema.
- Validation: 315 passed, 1 skipped on Python 3.13.5; `VALIDATION_PASS3.json` records the details.

## 0.2.1.dev0 — 2026-12-05

Second-pass sandbox and policy hardening.

- `Sandbox` capabilities are immutable. On POSIX, regular-file reads and atomic writes use
  descriptor-relative no-follow opening. The Windows fallback is not race-safe against concurrent
  hostile path swaps.
- `GuardrailPolicy` and `ToolSpec` are frozen and type-checked, so textual permission flags, NaN
  limits, mutable risk metadata and reassigned capabilities cannot weaken a gate after construction.
- The critic fails closed on missing success criteria and uses a trustworthy in-root regular-file
  check for `file_exists`.
- Writes are atomic, and rollback compares content hashes so a third-party edit is not overwritten.
- `llm_planner.py` validates sharing flags and snapshots allowed paths; `mcp_bridge.py` requires
  literal opt-in; `hardware.py` and the `npu-readiness` command provide a read-only provider
  inventory.
- Validation: 304 passed, 1 skipped on Python 3.13.5. The CI dependency repair that followed
  this candidate is recorded under 0.2.1.dev1.

## 0.2.0 — 2026-12-05

First public feature line: model-assisted planning, temporal memory, scenario mapping, parallel
read-only execution and an MCP bridge, all opt-in, with the offline defaults unchanged.

### Added

- Provider-neutral DTOs and backends for the OpenAI Responses API, Anthropic Messages API and a
  loopback Chat Completions endpoint, behind `LLMPlanner`. The model proposes bounded read-only DAG
  variants; success criteria, risk and confidence stay with the kernel.
- `causal.py` for SQLite temporal provenance and decay; `scenario.py` for bounded hypothetical
  comparison; `async_dag.py` for serial-barrier read-only execution; `mcp_bridge.py` for an
  operator-approved stdio server with explicit tool aliases and schemas.
- Release extras, the matrix CI, wheel/sdist validation and runnable examples.

### Fixed in the accompanying hardening pass

- Non-finite confidence and textually truthy policy flags previously reached the gate; both are now
  rejected fail-closed, with 19 boundary tests.
- The step budget was charged before its own gate, denying a legal single-step run at the boundary.
- A prepared sibling could still launch after an earlier sibling was denied; the opt-in
  `cancel_prepared_on_denial=True` skips it.
- `TemporalCausalGraph(require_recorded_at=True)` refuses unstamped provenance on events and edges.
- The MCP bridge validates both wire-style and SDK-style result fields and rejects missing or
  conflicting flags.
- Added privacy-minimising model-call telemetry, `scripts/offline_pytest_guard.py`, and the first
  hardening audit.

### Validation

- Baseline 84 passed; candidate 231 passed, 1 skipped on Python 3.13.5, and the offline suites on
  Python 3.10–3.13. Build, strict Twine check and a clean-wheel CLI smoke passed.

## Compatibility and rollback

Each version is additive against the previous one: no SQLite migration is required and new JSON
fields are optional. To roll back a change, revert it with a new commit; public history is not
rewritten. Source rollback does not undo filesystem effects or delete persistent memory data.
