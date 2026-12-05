# metacog-agent-kernel v0.2.1.dev1 — third-pass adversarial audit

**Audit date:** 2026-12-05 (Asia/Seoul). **Candidate:** `0.2.1.dev1`.
**Source:** prior local `metacog-agent-kernel-v0.2.1.dev0-security-upgrade.zip` (not a reimplementation). Remote branch `jarv/metacog-v02` was checked against `6320f401436eb090cf3098c1d25923c4522e48a4` before these edits. Remote main was 4 commits behind the feature branch. The prior full suite ran 304 pass / 1 optional skip locally on CPython 3.13.5; this candidate adds fail-first regressions.

## Socratic elenchus: a falsifiable premise

**Premise under interrogation:** “More tests and features make an agent's independent judgment proportionately more trustworthy.” This is a *critical reconstruction of an implicit engineering assumption*, not a literal quotation of the operator.

**Counterexample:** An `os.walk` search can return data from a sibling file when the caller asked to search one file. A read-only tool thus has a broader read scope than authorized. A green test suite that never creates a neighboring file cannot detect the violation.

**Answer:** Test count is not a safety metric. Track trust-boundary invariants and counterexamples independently of happy-path counts. Neither causal-scenario scores nor temporal precedence prove causal effects.

## Directly reproduced findings (baseline dev0, before fix)

| ID | Severity | Counterexample | Root cause | This patch |
| --- | --- | --- | --- | --- |
| P3-01 | High | `grep(path='wanted.txt')` matches `neighbor.txt` | File argument converted into its parent directory | Restrict to requested file or explicitly requested directory |
| P3-02 | High | `remove_path(path='shortcut.txt')` deletes target of in-root symlink | `.resolve()` silently alters the deletion object | Refuse symbolic aliases; delete direct regular files via secure unlink |
| P3-03 | High | `remove_path('nested')` recursively deletes entire directory | Broad destructive capability lacking separate per-entry authority | Forbid built-in directory recursion; require reviewed replacement executor |
| P3-04 | High | `fetch_text(http://127.0.0.1)` attempted connection when network was enabled | No destination allowlist, scheme or redirect constraints | Require explicit literal HTTPS FQDN allowlist; no proxies or redirects |
| P3-05 | Medium | `calc('1e309')` returns nonfinite; `calc('(2**64)**64')` outputs 4097-bit integer; `calc('exp(1000)')` leaks OverflowError | No per-step numeric size invariant | Finite floats, max 2048-bit integers, bounded AST and controlled numeric errors |
| P3-06 | Medium | `stats_of('1e308 1e308')` leaks exception and incomplete file text looks complete | No aggregate finite check; truncated read of file | Finite aggregate checks and complete-file enforcement |

## SNM scenario mapping (not causal proof)

| State | Attack transition | Consequence | Control after patch | Residual risk |
| --- | --- | --- | --- | --- |
| S0 authorized read | single-file grep → directory scan | unauthorized sibling disclosure | exact-file iterator | path race and POSIX/Windows differences |
| S0 authorized delete | aliased file → resolved target | wrong object deletion | lexical-to-canonical identity and secure inode-based delete | concurrency across local workspaces; owner should isolate |
| S0 enabled network | attacker-supplied URL → loopback | SSRF/data retrieval | operator-configured HTTPS host allowlist | trusted hostname DNS rebinding, route manipulation, remote redirects outside Python control |
| S0 numeric task | nested exponent → massive integer | CPU/memory pressure | intermediate number and tree caps | regex denial-of-service in grep; timed synchronous workers cannot be killed safely |
| S0 statistical read | file truncated → summary | invalid analytical conclusion | complete read or explicit failure | ground-truth data validity not proved |

## 4D ontology: objects and directions

- **Structural:** `ToolContext` includes `Sandbox` capabilities; `ToolRegistry` executes a named `ToolSpec`; `Guardrail` owns independent action permission, while `HeuristicCritic` owns success checks. A read-only label never expands the resource scope.
- **Temporal:** file paths are evaluated at execution time; inode pinning on POSIX reduces symlink time-of-check/time-of-use races, but Python threads can continue after timeouts. The audit and historical events must distinguish `occurred_at` from `recorded_at`.
- **Perspectival:** caller's path/goal, tool's apparent result, independent critic's evidence and operator authorization are different claims. Validation is not the same as authorization, and either is not the same as task success.
- **Directional:** request → policy → exact resource → operation → evidence; verify backward that returned records belong to the originally requested resource. No automatic causal proof is inferred from temporal graphs.

## NPU and CPU execution distinction

`npu-readiness` remains diagnostic only. `available_providers` is not proof of NPU operator placement. Actual NPU verification would require an isolated device, an operator-approved model, explicit provider/backend choice (e.g., QNN HTP), CPU-fallback checks, profiler trace and correctness comparison. This audit ran **no** NPU model and makes no energy/latency/performance claim.

Relevant primary guidance:
- https://onnxruntime.ai/docs/execution-providers/QNN-ExecutionProvider.html
- https://modelcontextprotocol.io/specification/2026-07-28/server/tools
- https://cheatsheetseries.owasp.org/cheatsheets/AI_Agent_Security_Cheat_Sheet.html

## Reproducible commands

```bash
python -m pytest -q -o addopts=''
python scripts/offline_pytest_guard.py -q -o addopts=''
PYTHONPATH=src python -m metacog_agent benchmark --json
PYTHONPATH=src python -m metacog_agent npu-readiness --json
python -m compileall -q src tests
```

All pass/fail numbers must be read from the validation JSON produced after this document. Prior remote Actions run `47524976567` belongs to baseline v0.2.0, not to this patch. Live LLM providers, real MCP stdio in this local Python environment, Windows security, CPU/regex worst-case budgets, PyPI release, post-merge remote CI and actual NPU inference are [UNVERIFIED] unless new independent evidence is recorded.

## Rollback and release gate

Revert the newly merged commit via a new reversal commit; do not force-push `main`. Restore an archived source ZIP to a separate worktree for local rollback. No SQLite migration; do not delete persistent memory data. If remote CI is pending/failing, keep the result visibly pending/failing, and do not claim release readiness.

## GitHub Actions first pushed commit: independent evidence and repair

The first dev1 branch push `b9384f2f64bfcc67b37143f6ddd519f78471cdfa` generated workflow run `47532662349`: all-extras integration jobs on Python 3.10 and 3.13 **passed 316 tests** each; minimal `[dev]` jobs on Python 3.10–3.13 **failed**, because `tests/test_hardening_regressions.py` exercised a JSON Schema-dependent MCP fake without listing `jsonschema` in the development test extra. The release distribution job was skipped. Correct the environment declaration by adding `jsonschema>=4.22,<5` to `[dev]`; preserve every regression assertion. All claims of the repaired remote CI must use the subsequent run's exact ID and conclusion after read-back.
