# metacog-agent-kernel 0.2.1.dev0 — second-pass adversarial audit

> **Status:** locally verified engineering candidate; **NOT deployed, published, or pushed**. All times 2026-12-05 KST unless explicitly stated. No paid vendor calls, external MCP server, or NPU model executed.

## Executive decision

**Candidate:** 0.2.1.dev0 for a controlled *feature branch* PR, **not production-ready**. Existing OpenAI/Anthropic/compatible APIs remain optional; offline planning remains the default. This pass prevents known sandbox information leaks, policy metadata escalation, false evidence of goal success, misleading user approvals, and some unsafe rollback races. It does not constitute formal security certification, filesystem virtualization or verified hardware acceleration.

**Source of truth:** GitHub public `hank3149-hue/metacog-agent-kernel`, `jarv/metacog-v02`, commit `6320f401436eb090cf3098c1d25923c4522e48a4`; user-provided original ZIP; prior local 0.2.0-hardening source ZIP; and this candidate's test and build artifacts. On this audit date remote branch comparison returned `identical` (0 ahead, 0 behind). The original remote CI run `47524976567` completed successfully in seven jobs; it does **not** test this second-pass source tree. Prior local hardening passed 231 tests with 1 optional MCP skip; the second pass passed **304 with 1 optional MCP skip** on Python 3.13.5. The previous GitHub CI 179/201 counts are historical upstream evidence, not interchangeable with local numbers.

## Elenchus: one implicit premise, one falsifying case

**Implicit premise under critique** (interpretation of project design aspirations, not a verbatim owner claim): *A system with many passed tests, repeated self-verification and adaptive components is thereby more reliable/safer in deployment.*

1. If a critic can return success without any success criteria or action evidence, is the mere existence of a Verify phase an independent check? **No.**
2. If a policy is validated once but mutable metadata can be downgraded later, does constructor validation enforce execution-time authority? **No.**
3. If a sandbox nominally restricts absolute paths yet `grep` follows an external symlink and returns a canary string, does its apparent interface prove isolation? **No.**
4. Can an available NPU provider name prove a model's operators ran on silicon? **No.** Enumeration is not execution/partition evidence.

**Falsifying question:** *Suppose 304 tests pass and one external symlink still leaks a private file through `grep`; is the agent “secure” because 300 tests passed?* **Answer:** No. Testing claims must be attached to specific invariants, threat models and supported platforms, and can be invalidated by a single credible counterexample. Neither one high-performing benchmark nor a proprietary model's self-rating measures policy correctness.

## Evidence-backed vulnerabilities and remediations

| ID / severity | Confirmed counterexample in previous local hardening | Root cause | Second-pass correction | Boundary after correction |
|---|---|---|---|---|
| P2-01 / **critical confidentiality** | Internal symlink to file outside sandbox; `grep` on `.` returned `credential_canary_12345` from the external file | `os.walk` and direct `read_text` bypassed uniform path/symlink validation | Lexically bound scan with symlink rejection and `Sandbox.read_text_secure()` guarded by POSIX dirfd/openat `O_NOFOLLOW`; stop incomplete/oversized scans | Residual regex CPU denial-of-service possible on pathological patterns; OS-level isolation still required for untrusted processes |
| P2-02 / high confidentiality | `list_dir` returned size of external symlink target (23-byte fixture); `list_files` exposed symlink name | `stat` dereferenced external symlink and enumeration did not enforce disclosure boundary | `lstat` returns neutral link metadata, no external size; external symlinks excluded from file matching | Scan results are not a private-access-control or multi-tenant system |
| P2-03 / high integrity | `HeuristicCritic.file_exists` accepted link pointing outside; empty success criteria with zero evidence returned success | Critic used filesystem path existence rather than trusted in-root regular file; vacuous truth | Critic uses secure regular-file check and fails when criteria absent | User-supplied criteria may be trivial/misaligned; independent semantic verifier remains recommended |
| P2-04 / **critical policy bypass** | Mutated `GuardrailPolicy.allow_critical = "False"` permitted CRITICAL tool | Mutable dataclass; string truthiness after constructor validation | Frozen policy, normalized immutable `blocked_tools` | Arbitrary in-process untrusted Python can still replace whole objects; policy enforcement needs process boundary for hostile code |
| P2-05 / high escalation | Registered `ToolSpec.risk` could be overwritten with `LOW` after registration | Mutable tool metadata | Frozen `ToolSpec` with validated typed risk/side-effect and snapshot tags | Malicious trusted plugin callable is still executable code; function closure cannot be rendered immutable |
| P2-06 / high filesystem integrity | Path checked, parent directory switched to external symlink before actual read/write | Time-of-check/time-of-use (TOCTOU) window | POSIX descriptor-relative no-follow open, bounded read, atomic replace with dirfd pinned | Windows path fallback is **NOT race-safe**; possible root-directory ancestor swaps; require filesystem namespace sandbox |
| P2-07 / high recovery | Rollback could overwrite third-party content or lose original invalid UTF-8 | Blind rollback and string snapshot, non-atomic writes | Byte snapshots, secure atomic write, SHA-256 comparison before restore/delete | Atomic replace itself does not provide multiwriter transactions; caller must use external locks for concurrent writes |
| P2-08 / high permissions | `Sandbox(allow_write="False")`, post-construction sandbox `allow_write="False"`, `LLMPolicy(share_goal="False")`, MCP startup `allow_start="False"`, approving callback returning `"False"` accepted as truthy | Loose truth testing of permission flags and callbacks | Explicit type `bool` and literal `is True` boundaries; freeze sandbox capabilities and allowed-path snapshot | `--yes` remains explicit unrestricted human approval at CLI surface; users must not confuse it with automatic safety certification |
| P2-09 / high spend controls | Mutable `Budget(max_seconds=NaN)` and counters could weaken caps after creation | Limits only validated at initialization | Validate counters, clocks and finite caps when gating; refuse negative/noninteger spend | Token reservations are still estimates, not provider billing amounts |
| P2-10 / medium availability | Bad tool timeout 0, NaN, infinity, `True` could enter timed execution | Incorrect timeout typing/bounds | Positive finite type checks at registration and invocation | Worker threads cannot be force-preempted after timeout; OS process isolation needed for hostile code |
| P2-11 / low reporting ambiguity | A provider string such as `QNNExecutionProvider` could be misconstrued as verified silicon work | Conflating EP availability with device execution | Read-only `npu_readiness()` and `npu-readiness` CLI **always** report `npu_execution_verified=false` | No model artifact, compiled NPU graph or device benchmark exists; no claimed performance gain |

**New test file:** `tests/test_security_second_pass.py`, with parametric attack inputs and specific regression assertions. Existing `tests/test_hardening_regressions.py` and the upstream regression suite preserved. For exact source patches, inspect the delivered unified diff and module docstrings. Avoid interpreting a `pytest` pass as a penetration-test certificate.

## SNM — Scenario Network Mapping (bounded qualitative graph)

This is a scenario graph for test planning, **not** empirical probabilities or causal identification:

```text
Source input -> policy/config gate -> model/offline candidate -> plan DAG
     |                |                    |                  |
  linked path      string bool          refusal/timeout     unsafe metadata
     v                v                    v                  v
 external leak    permission drift     STOP, do not route   escalate tool risk
     |                |                  around refusal        |
     +------> independent effect/verification boundary <------+ 
                              |
                     trace + rollback evidence
                              |
                       operator acceptance
```

| Scenario | Trigger / time phase | Hard invariant and test evidence | Remaining failure channel |
|---|---|---|---|
| S0: offline normal | present; no vendor credentials | default remains offline; existing benchmark passes | benchmark fixtures not real workloads |
| S1: untrusted input | external symlink during scan | grep/list/find safe tests; link contents never returned | OS directory race on unsupported platforms |
| S2: policy drift | after validated construction | frozen policy, ToolSpec, Sandbox capabilities, budget state re-check | arbitrary trusted Python can subvert runtime |
| S3: no proof | no success criteria or outside file | Critic fail-closed | weak positive criteria still possible |
| S4: concurrent write | third-party alters file post-write | SHA-256 rollback conflict refuses overwrite | no transaction isolation for all writers |
| S5: parallel denial | asynchronous prepared nodes, one denied | prior opt-in strict `cancel_prepared_on_denial` tests | running sync task cannot be preempted |
| S6: historical replay | event observed T1, recorded T2>T1 | prior `require_recorded_at` opt-in | operator can mislabel T2; no causal ID |
| S7: provider refusal | OpenAI/Anthropic refusal, truncation | prior fake-SDK contract tests + strict refusal behavior | live behavior and vendor changes [UNVERIFIED] |
| S8: MCP schema drift | malformed output or snake_case result | prior isolated MCP contract tests | live latest SDK stdio [UNVERIFIED] |
| S9: NPU acceleration | operator chooses NPU EP | only diagnostic availability assertion | actual model placement, power and latency [UNVERIFIED] |

Failure modes are related, not independent: bad policy metadata can cause bad execution and invalid verification in a cascading graph. Counting one failure as three independent incidents would exaggerate incidence; risk weights must be validated against observed operating data before probabilistic prediction.

## 4D ontology — bounded model of authority and time

1. **Structure** (objects, properties, relationships): `ToolSpec {risk, side_effect, fn}`, `GuardrailPolicy {allowed}`, `Budget {limits, counters}`, `Sandbox {root, capabilities}`, `Plan {nodes, criteria}`, `Critique {ok, reasons}`, `CausalEvent {observed_at, recorded_at, source}`. `LLM` suggests candidates but *may not grant* authority. `Critic` verifies criteria but cannot replace OS policy.
2. **Time:** user-supplied historical observation at T1 differs from proof of when an agent learned it at T2; `as_of<T2` must exclude late-known data in strict temporal queries. POSIX `resolve` then `open` is a separate microsecond-scale time-of-check/use problem: secure operations must bind to an already opened directory/file descriptor.
3. **Perspective:** researcher optimizes scenario coverage, product developer protects backwards compatibility, security engineer asks whether state/metadata are untrusted, operator grants device/provider budget, and release engineer distinguishes local artifact from remote deployment. None can unilaterally certify success in the other domain.
4. **Direction:** forward `input->candidate->policy->execution->effect->verification->memory`, backward `claimed outcome->verified criterion->grounded observation->exact executing tool->gate decision->operator scope`. A missing reverse edge changes status from *verified* to *unknown*.

**Causal inference warning:** A graph edge, temporal ordering, benchmark score or intervention suppression is not a randomized causal effect. Scenario ranking may exclude pruned paths, and `as_of` cannot retroactively recover a falsely recorded provenance time.

## NPU — capability boundary, not claimed integration

`npu_readiness()` is an offline, read-only inventory: detect optional ONNX Runtime provider names, list potential NPU families, and explicitly set `npu_execution_verified=false`. This **does not** add an ONNX runtime dependency or change default planner/provider behavior. Qualcomm QNN EP documentation describes different CPU, GPU and HTP backends: the presence of provider metadata is **not evidence that a graph partition was executed on an NPU**.

For a future *approved device* experiment capture: exact physical NPU/SOC, driver, SDK/EP and model hashes; fixed test/quantization inputs; assigned vs CPU-fallback operators; repeated p50/p95 latency, throughput, memory and joules; output-equivalence under the same goal; temperature/power constraints; and safety-policy consistency. Do **not** equate a faster token generator with a safer or more accurate reasoning/policy engine.

## Reproduction and acceptance gates

```bash
# from candidate source root; Python 3.13.5 + pytest installed
python -m pytest -q -o addopts=''
python scripts/offline_pytest_guard.py -q -o addopts=''
PYTHONPATH=src python -m metacog_agent npu-readiness --json
PYTHONPATH=src python -m metacog_agent benchmark --json
python -m compileall -q src tests

# after a legal dependency install, from local checked-out branch:
python -m pip install '.[dev,release,openai,anthropic,compatible,mcp]'
python -m pytest --disable-socket --allow-unix-socket -o addopts='' -q
python -m build
python -m twine check --strict dist/*
```

First section tested offline here. Second section is **future verification**, not a command claimed to have been run. Current local container has Python 3.13 only, no `mcp` SDK, `build`, or `twine`; one optional MCP test skips. Upstream CI reports Python 3.10–3.13 results for its *unchanged* upstream version, and cannot prove this candidate works on those runtimes. Local distribution build using installed setuptools PEP 517 backend, clean wheel installation, source package inspection and cryptographic hashes are covered by accompanying manifest; Twine strict cannot be claimed for this candidate.

**Security acceptance:** independent fresh-code peer review + POSIX race/symlink adversarial tests + explicit Windows threat-boundary review + external MCP isolation + provider API consent + current CI matrix must precede any production statement. **Release criterion:** wait for approved branch-only push and modified-commit CI; no main merge, tag, PyPI publication or paid inference is granted by this document.

## Remaining technical debt / rollback

- The critical `remove_path` tool can recursively delete directories when an operator explicitly allows CRITICAL and removes its block; it still has path-based deletion races. Keep the default blocked, do **not** opt into destructive operations on adversarial workspaces. Hardening arbitrary directory deletion requires a separate consented API redesign.
- Regex matching is bounded by bytes and count but not by regex computational complexity; crafted regular expressions can exhaust worker time. Use subprocess or deterministic regex engine for untrusted patterns before running them unattended.
- Windows path-based `open` / replacement fallback is **not TOCTOU resistant**. Do not claim hostile multiwriter directory isolation outside a POSIX dirfd implementation and OS sandbox.
- Registry in-process callbacks, arbitrary imported Python providers, MCP server executable and `--yes` high-risk action approval are trusted-code boundaries; malicious plugins need subprocess/VM containment, read-only mounts and egress policy.
- `fetch_text` with `allow_network=True` is a potential SSRF/redirect egress surface; default is disabled. Future proxy policy must bind DNS resolution, redirects, IP ranges and approved hosts at network layer.
- Privacy: trace handling may contain filenames or raw tool errors; audit retention and access independently. Existing SQLite memories and models are not encrypted by this candidate.
- Bench fixtures do not measure causality, expert judgment, developer retention, realistic NPU performance or vendor correctness.
- Roll back from the immediately prior 0.2.0-hardening tree with reverse unified diff, or unpack that exact preserved ZIP, and restore original version metadata. Preserve memory databases and review files written during any run; source rollback does not undo real side effects.

## Consulted official normative material

- [OpenAI Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs?api-mode=responses) — explicit refusal/incomplete checks.
- [MCP Tools spec 2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28/server/tools) and [stdio transport](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio) — schema validation, `isError`, explicit cancellation and process boundary.
- [ONNX Runtime Qualcomm QNN EP](https://github.com/onnxruntime/onnxruntime-qnn/blob/main/docs/execution_providers/QNN-ExecutionProvider.md) — provider options, device execution and profiling.

*No third-party material is treated as an instruction to this source tree. Sources support interface expectations only, not deployment claims.*
