# metacog-agent-kernel 0.2.2.dev3 — seventh independent audit

## Source, authority and epistemic limits

- Baseline: public `main` commit `25b1c54da61bde5c51eef0105aa2caeb853048b2`, version `0.2.2.dev2`. This was checked directly against the remote repository's `main` branch and package metadata.
- Baseline independently re-tested on CPython 3.13.5: **411 passed / 1 optional test skipped**.
- New candidate: `0.2.2.dev3`, with incremental changes to the existing codebase; no private assistant configuration or skill body used as source material.
- The evidence below is limited to the observed tests and code. It is not a certification of arbitrary untrusted Python code, hardware NPU acceleration, third-party identity authentication, full Git-history confidentiality, or vendor API uptime.

## Socratic counterexample — remembered evidence is not necessarily durable evidence

**Premise interrogated:** “Once a memory item is committed to SQLite, its reinforcement evidence is reliable across parallel agent runs.”

**Counterexample:** Four independent SQLite connections concurrently perform 45 updates each against one pre-existing lesson (expected successes = 181). Before repair, two runs recorded only 46 and 47 successes respectively. A follow-up ten-test fail-first suite also reproduced numeric poisoning, invalid decay and concurrent same-connection misuse. SQLite made *individual* writes atomic, but it could not repair a stale read–modify–write sequence outside a shared write transaction.

**Consequence:** Recall ranking, confidence calibration and learned policy weight could be derived from arbitrarily incomplete evidence when independent agent processes update the same memory database.

## Evidence-backed findings and fixes

| ID | Impact | Baseline evidence | Correction | New regressions |
| --- | --- | --- | --- | --- |
| P7-01 | High | Multiple independent SQLite connections lost 120–135 of 180 increments | `BEGIN IMMEDIATE` wraps read–merge–write, explicit commit/rollback; same-connection `RLock`; 20s busy timeout | Cross-connection upsert/reinforce and shared-connection stress |
| P7-02 | High | Concurrent use of a single `check_same_thread=False` SQLite connection raised `sqlite3.InterfaceError` | Serialize mutable operations with per-instance reentrant lock | 4-thread same-connection stress |
| P7-03 | Medium | `reinforce(..., amount=NaN/inf/negative/text)` produced invalid state or raw error; NaN lesson weight caused SQL NOT NULL error | Reject invalid and nonfinite learning weights/counts before persistence | Five invalid amounts and NaN lesson fixture |
| P7-04 | Medium | `decay(0)` raised `ZeroDivisionError`, inconsistent with validated API contracts | Explicit finite positive half-life requirement | `decay(0)`, `decay(NaN)` |
| P7-05 | Medium | `decay()` updated only first 200 lessons because it called a paginated display API | All keys processed in bounded 256-row keyset pages within one transaction | 210-record fixture, all 210 updated |
| P7-06 | Medium | Unsupported schema version was not verified; simultaneous first opens could create multiple version rows | Validate stored version; reserve schema version initialization writer | Unsupported schema and multiprocess initialization |
| P7-07 | High | An approver exception propagated out of `MetacogKernel.execute` before failure accounting/rollback | Exceptions convert to denied approval; emit exception *type* only; continue safe failure path | Synthetic unavailable approval service |
| P7-08 | High (optional) | Original `Approver` protocol accepted any Boolean without a durable actor/action/expiry/replay contract | Add opt-in operator-owned SQLite `ApprovalLedger` with cryptographically random single-use grant, canonical exact-action fingerprint, actor scope, expiry, atomic consume | Wrong actor/action/goal, expiry, replay across sessions and concurrent consumption |

**Approval limitation:** The ledger cannot verify the identity of the actor issuing a token: only an externally authenticated operator may own its `issue()` path. It is an optional database-backed capability that the host can use by providing `Guardrail(approver=ledger.bind(actor, token))`. The ordinary Boolean test/demo approver remains available for backwards compatibility, so merely installing the package is **not** an end-to-end identity or OS-sandbox security guarantee. Production operators must implement authenticated issuance and separate network/OS policy.

## Scenario Network Mapping (SNM)

```text
parallel agent run ─► stale lesson SELECT ─► last-writer-wins UPDATE
                 └► missing reinforcement ─► under/overweighted policy evidence
                                      └► incorrect plan selection/confidence

operator approval ─► exact tool + args + goal + risk + actor + TTL
                └► shared SQLite begin-immediate consume ─► one allowed attempt
                └► replay/different actor/argument/expired ─► deny

external approver exception ─► DENY and audit event ─► no unauthorised tool call
```

These are structural failure paths, not measured incident probabilities.

## 4D ontology interpretation

1. **Structure:** `Lesson`, evidence counters, SQLite writer, `ApprovalRequest`, issuer, actor, action fingerprint, one-time grant, execution and audit record are separate entities and authority roles.
2. **Time:** Operator-issued grant has absolute issuance, expiry and consumption timestamps; a memory update transaction commits before the reinforcement can be observed by another writer. No claim of cryptographically secure timestamps.
3. **Perspective:** Planner confidence, operator approval, executable tool, persisted learning evidence and critic verdict must not be conflated. A database transaction can enforce consistency, but cannot authenticate a user or establish the underlying truth of a memory.
4. **Directional verification:** For a memory weight, trace backward to a transactionally consistent count; for a privileged action, trace backward to its exact immutable request and one-time authorised grant. Host-side authentication remains outside the library.

## NPU applicability

All findings above concern host CPU and SQLite control-plane correctness. No NPU was used. Hardware claims require real execution with an appropriate Execution Provider, fallback disabled or profiled where supported, equivalent output checks and measured latency/power/energy; availability detection is not execution evidence.

## Independent verification contract

Run from the repository root:

```console
python -m pytest -q -o addopts=''
python scripts/offline_pytest_guard.py -q -o addopts=''
python scripts/check_repository_hygiene.py --history
python -m compileall -q src tests
python -m metacog_agent benchmark --json
python -m build
python -m twine check --strict dist/*
```

Some commands require optional declared packages; if unavailable locally, record this explicitly and use GitHub Actions as independently observed CI evidence only after checking the run ID and job results. Do not infer a remote status from local build success.

## Residual risk and rollback

- Arbitrary malicious Python code in the same interpreter can ignore library tool contracts and access OS APIs. OS/process sandboxing and egress controls are still external requirements.
- Timed-out effectful threads cannot be forcibly cancelled; the existing `side_effects_unknown` halt is accounting, not rollback.
- SQLite single-writer serialization does not make the underlying *meaning* of lessons true; provenance and cross-source contradiction checks are future evaluation work.
- Approval tokens are only safe if issuer rights, database access, actor authentication, and filesystem permissions are controlled by the host. Host compromise bypasses this ledger.
- Windows/macOS adversarial filesystem and regex process tests and real model/NPU executions remain unverified locally.
- Versioned update is additive and preserves previous data layout; rollback source via a normal Git revert of the future merge commit. Do not force-push public history. Existing approval grants should be expired/revoked administratively if host integration changes.

Sources: [OWASP AI Agent Security Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/AI_Agent_Security_Cheat_Sheet.html); [SQLite Transaction](https://sqlite.org/lang_transaction.html); [SQLite Isolation](https://sqlite.org/isolation.html); [ONNX Runtime QNN Execution Provider](https://onnxruntime.ai/docs/execution-providers/QNN-ExecutionProvider.html).
