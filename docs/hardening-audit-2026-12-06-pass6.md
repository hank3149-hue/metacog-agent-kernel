# Sixth-pass adversarial audit — 0.2.2.dev2

Date: 2026-12-06 (Asia/Seoul). Parent commit `e6c8c53c16fdb6a70daaa0f63fe18c04976b2158` (0.2.2.dev1); local Python 3.13.5. Source archive CRC and 66/66 manifest entries checked before edits.

## Executive assessment

**Repeated implicit premise:** A risk tier checked at a central gate defines the tool's *effective* execution rights. **Elenchus counterexample:** a READ-labelled callback receives the writable workspace sandbox and writes a synthetic file without approval. The central policy can be correct while the execution layer grants excess capabilities. No remote user files or credentials were touched.

### Reproduced failures (fail-first)

| ID | Severity | Observed before correction | Change and verification |
|---|---|---|---|
| P6-01 | P1 | READ tool created a file using the framework context | Read-only view injected at tool runner; regression checks no file appears |
| P6-02 | P1 | NONE tool created a file despite declarative purity | Same attenuation, applied to BOTH classifications |
| P6-03 | P1 | Async `READ` binding wrote using writable context | Async context attenuated before dispatch; trusted MCP external read remains functional |
| P6-04 | P1 | Approval request nested values aliased actual args | `deepcopy` on boundary; source arguments unchanged after mutation of request snapshot |
| P6-05 | P2 | SQLite `INSERT OR REPLACE` silently erased episode with same ID | Append-only `INSERT`; duplicate ID is now a detectable error |
| P6-06 | P1 | With `allow_critical=True`, CRITICAL risk returned ALLOW for high confidence | Explicit operator override allows ASK, not unattended ALLOW |

Local baseline: 405 passed, 1 skipped. Six new tests failed before their fixes. Local corrected suite: 411 passed / 1 skipped. An existing async test asserted sandbox *object identity*; the new stronger safety contract requires write denial, so that assertion was revised to test `root` equality and `allow_write=False`, retaining placeholder and result checks. Real MCP server not called.

## Scenario Network Mapping

1. READ tool mislabel → correct gate ALLOW → overly privileged execution context → unsolicited workspace write → critic records apparent success. Containment: trusted capability attenuation at framework API call.
2. Approval callback receives shallow arg alias → changes nested object → actual tool receives different argument → compromised authorization evidence. Containment: independent nested argument snapshot.
3. CRITICAL policy override → no interactive ASK → unattended destructive call. Containment: mandatory ASK; DENY remains default.
4. Episode identifier reused → replacement SQL → previous trace silently lost → polluted historical memory. Containment: append-only insert; operator handles collision.

These are causal *failure models* supported by deterministic counterexamples, not estimated empirical incident probabilities.

## 4D Ontology

- **Structural:** Policy decision / tool specification / actual ToolContext capabilities / approval snapshot / saved episode are separate entities with explicit boundaries.
- **Temporal:** An episode ID is a history identifier, not an update handle. Duplicate writes must preserve original information. Approval parameters are snapped at review time.
- **Perspectival:** Planner declares an intended READ, policy grants ALLOW, executor enforces only permitted view. Neither self-label nor policy statement is sufficient without actual enforcement.
- **Directional / reversible:** Request → gate → approval → execution → trace → memory, with backwards verification. No code produced here guarantees undoing arbitrary Python OS operations.

## NPU boundary

No NPU or GPU inference was performed. Existing `npu-readiness` remains diagnostic and does not attest execution, throughput, energy, accuracy or CPU fallback. Real proof requires hardware-specific session and profiling evidence, including explicit fallback checks.

## Privacy and supply chain

No user-owned private skill, prompt corpus, private plugin configuration, private execution history or identifying invocation names were incorporated in source, docs, commit messages or test fixtures. Repository hygiene checks are retained. The audit cannot certify hidden variants, remote forks or private reference documents it did not receive. Preventing previously committed sensitive text from being visible requires incident-driven remediation and explicit authorisation, not blind history rewriting.

## Residual risks and stop conditions

- **Critical:** This is *not* an OS sandbox. Malicious in-process tools can use Python `open`, sockets, `ctypes` or native extensions. Do not load hostile tools without process isolation.
- **High:** The approval callback is a caller-supplied function, not an identity-bound one-time approval ticket. Do not use `approve_all` in production for risky tools.
- **Medium:** Multi-connection concurrent updates to SQLite lessons can still cause lost-update races; a future transactional redesign needs separate fail-first concurrency tests.
- **Other:** Windows filesystem races, actual provider billing and side effects, real MCP servers, real NPU inference and hostile network behaviors not tested.

## Reproducibility

```
python -m pip install '.[dev]'
python -m pytest -q -o addopts=''
python scripts/offline_pytest_guard.py -q -o addopts=''
python -m compileall -q src tests
python scripts/check_repository_hygiene.py
```

The real release package, Python version matrix, Twine strict, and GitHub Actions checks must be independently verified, not inferred from the local run. Rollback by reverting the merge commit in a new PR; do not force push main.

## Reference standards (context, not claims of achieved certification)

- OWASP, [AI Agent Security Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/AI_Agent_Security_Cheat_Sheet.html): action-scoped authorization and least privilege.
- SQLite, [Isolation in SQLite](https://sqlite.org/isolation.html): serialised writers and transactions; does not by itself prevent application-level read-modify-write races.
- ONNX Runtime, [QNN Execution Provider](https://onnxruntime.ai/docs/execution-providers/QNN-ExecutionProvider.html): CPU fallback and HTP profiling required for actual accelerator evidence.
