# v0.2 architecture and verification

## Trust boundaries

```text
Owner configuration -> scoped PlanRequest -> provider / fake backend
                                           -> untrusted JSON
trusted fallback plan + original criteria -> validator -> read-only candidates
  -> existing EV calibration -> action risk/budget gate -> local tool -> critic

explicit evidence -> temporal SQLite graph -> hypothetical bounded scenario paths
explicit scoped DAG -> budget/policy reservation -> serial barriers / parallel reads
                                                  -> optional vetted MCP alias
```

The synchronous kernel keeps its existing behavior. The pluggable planner builds on
existing read-only survey plans for inspect/generic objectives; it cannot generate
new writes, shell commands, arbitrary network requests, or alter success criteria.
Read anchors must match the baseline and remain present. Optional reads must target
operator-allowed relative paths. Placeholders are rejected in model-authored paths
in this release; the existing trusted planner retains its original binding feature.
Model calls have per-run and shared token/time limits; token reservations are local
estimates, not a statement of invoiced tokens. An injected backend implementation
is trusted Python code and responsible for honoring its timeout.

The causal graph is optional and does not infer causal edges from coincident log
entries. Write events with stable IDs, timezone-aware observation/recording times,
and provenance. Query using an explicit `as_of`; optionally weight edges by
half-life, or limit evidence classes. The scenario comparison runs two to eight
worlds with matched search limits; suppressing an event removes hypothetical paths,
not historical evidence. Beam-pruned branches and heuristic scores are not proof of
intervention effects. Use `MemoryStore.causal_graph()` for a caller-owned graph
connection sharing the database file; close it explicitly or use a context manager.

The standalone asyncio executor is for a trusted existing DAG, not a replacement
for `MetacogKernel.run()`. It returns action completion data, not proof of goal
success. A read-only convenience entry point resolves dependencies, reserves budget
and applies the existing gate before I/O. Independent, explicitly named read tools
can overlap; unmarked nodes are barriers in the trusted scheduler. A cancelled
sync thread may continue until its callable returns; never mark write tools
parallel-safe or add them to the read-only runner. The stdio MCP bridge starts only
with operator approval, requires a local fixed allowlist and input/output schemas,
and checks structured results. A third-party process is not sandboxed by the MCP
protocol; use only reviewed servers and isolate untrusted code outside this SDK.
Provider tools, MCP sampling, HTTP MCP, and autonomous effect approvals are not enabled.

## Verification

- Offline CI denies Internet sockets; optional integration uses the official MCP
  SDK and a harmless local stdio server. Adapter tests use injected clients.
- Benchmark remains the four-task offline fixture. It reports safety stops apart
  from success. Do not interpret calibration confidence as measured accuracy.
- CI builds wheel/sdist, checks both with Twine, and smoke-tests a clean wheel
  install. Build checks do not publish to PyPI.
- Opt-in next gates: run a consented real-model contract smoke per provider; record
  model and SDK versions, status, latency, token use, and safe fallback/stop
  behavior. Do not include credentials, provider payloads, or private files.

## Local hardening addendum (2026-12-05; not upstream-merged)

Read [`hardening-audit-2026-12-05.md`](hardening-audit-2026-12-05.md) for reproducible counterexamples and results.
The guardrail rejects non-finite confidence before permission decisions, and the
policy/budget constructors reject misleading truthy permission strings, NaN limits,
and negative or ill-typed counters. The synchronous
step budget is reserved after the pre-action gate, matching the async boundary.
`AsyncDAGExecutor.execute(..., cancel_prepared_on_denial=True)` is an optional
strict-preparation mode; the legacy default is preserved.
`TemporalCausalGraph(require_recorded_at=True)` refuses unstamped provenance
on events and edges; this does not authenticate timestamps or prove causality.
The MCP result contract accepts validated snake_case and camelCase SDK fields
but remains fail-closed on errors, inconsistent aliases, and malformed content.
Provider telemetry records latency and outcome without copying model inputs.
No source-only change is evidence of successful live provider, NPU, or PyPI deployment.
