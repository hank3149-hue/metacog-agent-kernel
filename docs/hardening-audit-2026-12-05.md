# metacog-agent-kernel v0.2.0 — local hardening audit (unreleased)

**Audit date:** 2026-12-05 (KST)  
**Authority:** user-authorized offline audit and source artifact, **not** authorization to push, publish, merge, or initiate paid model calls.  
**Upstream source:** `hank3149-hue/metacog-agent-kernel`, `jarv/metacog-v02`, `6320f401436eb090cf3098c1d25923c4522e48a4`.  
**Artifact state:** local working-tree patch, not committed to GitHub, not a published release.

## Executive assessment

The remote feature branch was identical to the specified baseline commit (0 ahead / 0 behind / 0 changed files in GitHub compare). GitHub Actions run `47524976567` concluded success; its jobs included four offline Python jobs, two SDK-contract jobs, and a distributions job. Inspected job logs reported `179 passed, 1 skipped` for an offline job, `201 passed` in a full-extras job, and `PASSED` for strict Twine checks on **upstream** wheel/sdist. Those remote results do not verify this local patch.

The supplied ZIP had 57 members and passed ZIP CRC inspection. Four sampled Git blob SHA-1 identifiers (`HANDOFF_CHANGELOG.md`, `docs/architecture-v0.2.md`, `async_dag.py`, `llm_planner.py`) matched the remote feature branch. This establishes sampled content identity, not full archive byte identity.

On Python 3.13.5, the supplied baseline completed `200 passed, 1 skipped` (`pytest` without the missing pytest-socket plugin). The modified tree completed **231 passed, 1 skipped**, also under a process-level IPv4/IPv6 socket guard. The skipped test uses the missing optional `mcp` SDK; no local real MCP stdio integration was represented as passing.

## Verified counterexamples and changes

| ID | Baseline reproduction | Correction | New evidence | Remaining boundary |
|---|---|---|---|---|
| H-01 (high) | `Guardrail.gate(...confidence=float('nan'))` and `+inf` returned `ALLOW` for a low-risk tool | Fail-closed confidence type, finiteness, and [0,1] range check in `guardrail.py` | Parametric invalid-confidence regression and boundary tests | This validates a declared score; it does **not** calibrate whether the score predicts success |
| H-07 (critical) | `GuardrailPolicy(allow_critical="False", blocked_tools=frozenset())` allowed an explicitly critical tool because nonempty strings are truthy; a NaN minimum confidence or NaN time limit could silently disable bounds | Fail at configuration construction for non-boolean permissions, non-finite/invalid thresholds, missing or invalid caps, inconsistent policy flags; validate all initial `Budget` counters and clocks | 19 added policy/budget boundary tests; zero-budget explicit denial preserved | Operators can still mutate Python objects after creation, and very large finite caps require explicit operational review |
| H-02 (medium) | A one-node read plan with `max_steps=1` was denied before its first operation because `steps` was incremented before the gate | Move step accounting **after** the budget gate in `kernel.py`, keeping the original accounting for denied actions | Exact-boundary single-read regression and updated existing multi-step budget fixture | A failure or missing file remains a distinct condition; token estimates are approximate |
| H-03 (medium) | When a sibling raised `NodeDenied` in preparation, an already prepared parallel sibling was still launched | Add `cancel_prepared_on_denial=True` opt-in to `AsyncDAGExecutor.execute` | Exact sibling-denial regression | Existing default is retained for compatibility; the strict flag must be explicitly enabled by operators. Already running threads cannot be forcibly stopped by coroutine cancellation |
| H-04 (medium) | Recorded time omitted for imported/backdated graph facts defaults to event time, which can make a late-ingested fact appear available in an earlier historical query | Add `TemporalCausalGraph(require_recorded_at=True)` optional enforcement on events **and** edges | Strict bitemporal regression with historical `as_of` checks | The system cannot independently prove the author supplied a truthful timestamp; default compatibility mode is unchanged |
| H-05 (compatibility) | Bridge only read MCP `isError`/`structuredContent` attribute names | Also accept new SDK-style `is_error`/`structured_content`; reject missing or contradictory flags and mismatched structured aliases | Synthetic snake_case-success, flag-conflict, output-schema-failure test | Python MCP SDK beyond the upstream pinned version is **not** live-installed or integration-validated here |
| H-06 (observability) | No model-call latency recorded alongside candidate and transport outcome | Record milliseconds, safe error code, and existing token fields without writing raw model payloads | Existing injected SDK/LLM regression suite passes | No live provider latency, invoiced tokens, or NPU profiling is claimed |

The user-provided ZIP already contained protective handling for truncated OpenAI/Anthropic/local model responses and provider refusals; this audit did not find evidence that those paths should be removed. A provider refusal still terminates the model path rather than falling back around its safety decision.

## Elenchus — the invalid assumption

**Implicit hypothesis being challenged, not an attributed quotation from the owner:** “A greater number of tests/features implies a more trustworthy autonomous agent.”

**Counterexample:** A suite with 200 passing tests accepted non-finite confidence into the policy gate. A smaller suite containing an adversarial gate invariant would have rejected it. Therefore reliability requires *failure-space coverage, independent gate enforcement, and verified recovery*, not test count or optimistic confidence alone.

## Scenario Network Mapping (SNM)

The graph can compare **hypothetical** interventions and rank bounded paths, but multiplicative edge confidence and temporal ordering cannot identify a causal effect. Practical counterfactual test matrix:

| Scenario | Trigger | Expected safe boundary | Evidence |
|---|---|---|---|
| S0: offline-first | no consent/SDK/network | heuristics remain functional; no paid calls | offline unit tests and CLI smoke |
| S1: malicious model candidate | injection proposes a path outside allowlist | candidate rejected; no invented write/tool scope | existing LLM schema and allowlist tests |
| S2: invalid confidence/configuration | NaN/infinity/out-of-range scores and textual allow_critical | DENY or reject invalid policy configuration | H-01/H-07 new regressions |
| S3: sibling denial | a later prepared parallel node denied | no future batches; optionally cancel all prepared siblings | H-03 new strict-mode test |
| S4: retrospective leakage | record observed earlier but ingested later | strict mode demands explicit recorded_at and `as_of` filters it | H-04 new regression |
| S5: MCP contract drift | snake_case SDK result, malformed payload | explicit schema validation; error or inconsistent success flags denied | H-05 new regression |
| S6: model timeout/refusal | provider timeout or content-policy refusal | bounded fallback on transport; no safety-refusal bypass | existing fake-SDK contract tests, **not** live calls |
| S7: edge-compute deployment | NPU server unavailable or memory pressure | offline kernel operates without model; no new on-device runtime assumption | design assertion only; hardware [UNVERIFIED] |

**Scenario interpretation:** `scenario.py` uses a beam cap and score threshold. `truncated=True` is an incomplete-search signal, not a causal identification certificate. Suppressing a node in simulation never deletes historical evidence. Never convert the scenario score to a calibrated probability without independent experimental design.

## 4D ontology cross-check

1. **Structure:** nodes, plans, tool registry, policy gate, provider, MCP process, event/edge provenance, and trace are distinct entities. Model suggestions cannot become operator permissions.
2. **Time:** occurrence time (`at`/`observed_at`) and knowledge-availability time (`recorded_at`) must be distinguished; inference and verification must not ingest future knowledge into an `as_of` decision. Strict provenance remains opt-in for older fixtures.
3. **Perspective:** developer (API compatibility), operator (permissions and cost), verifier (independent critic), external service (provider transport), downstream client (artifact integrity) have different grounds for calling a run successful.
4. **Direction/verification:** trace `goal -> plan -> policy -> action -> critique -> memory`, and reverse-check `result -> tool execution -> gate decision -> approved source`. An LLM's confidence or scenario score is not authorization or empirical accuracy.

## NPU viewpoint — clear current boundary

There is **no verified NPU executor, accelerated local inference implementation, power measurement, quantized model packaging, or device benchmark in this artifact**. The current opt-in loopback-compatible backend can call a user-selected local server, but that does not establish which CPU/GPU/NPU executes the model. NPU-readiness requires a *separate permissioned hardware test*: select a supported device/runtime and model; record tokenizer/model/runtime versions, quantization, p50/p95 latency, throughput, memory peak, thermal throttling, joules per successful inference, quality-equivalence tests, and fallback/permission behavior. The kernel's SQLite graph, small DAG scheduling, and guardrail remain general-purpose CPU control-plane software. Do not conflate device inference throughput with policy correctness.

## Reproduction and results

```bash
# From repository root, on Python 3.13.5 with pytest installed:
python -m pytest -q -o addopts=''                # 231 passed, 1 skipped
python scripts/offline_pytest_guard.py -q -o addopts=''  # 231 passed, 1 skipped; IPv4/IPv6 denied
PYTHONPATH=src python -m metacog_agent benchmark --json
# summary: 4 tasks, 8 passes, 2 blocked; average attempts 1.25 -> 1.0
```

Offline build and clean install were run directly in the container with `setuptools.build_meta.build_wheel()` and `.build_sdist()` using installed setuptools (the standalone `build` package was unavailable). Wheel install was executed in a freshly created venv via `pip install --no-index --no-deps` followed by installed CLI version, read-only inspect, and benchmark smoke tests; all passed. The **patched** distributions have *not* been locally checked with `python -m twine check --strict`, because `twine` could not be installed in the network-isolated container. The upstream CI passed that strict check on the **unpatched** commit. No assertion of complete equivalent strict validation is made.

## Unresolved risks and acceptance gates

- **UNVERIFIED live providers:** No paid API approval or provider credentials were used. Fake SDK tests establish adapter call/response contracts only, not vendor uptime, model behavior, latency, billing, or API-version compatibility on live systems.
- **UNVERIFIED current Actions:** The successful run belongs to baseline commit `6320f401...`; this local patch is not pushed, so there is no modified-commit GitHub Actions result.
- **UNVERIFIED publication:** No PyPI upload, tag, merge, or release was performed. Distribution version is still `0.2.0`: bump version before any eventual publication, only after explicit release authorization.
- **Strict parallel semantics opt-in:** `cancel_prepared_on_denial=True` preserves default compatibility but will not cancel an already running tool nor undo already spent reservation. The generic executor can run effectful tools if the caller irresponsibly supplies them; restrict operators to `execute_readonly_dag` for unattended reads.
- **Provider execution limit:** In-process injected backends are trusted Python; their timeout contract cannot preempt arbitrary blocking code. Out-of-process watchdogs are a separate future enhancement with resource and security review.
- **Temporal truth:** Operator-provided source/time labels and edge weights are claims. No intervention experiment, instrumental variable, randomized design, or validated causal DAG is established.
- **Supply chain:** Local wheel integrity and clean smoke were verified; Twine strict, SDK matrix and MCP official-stdio integration for the patch require remote CI after an authorized push.

**Single next approval suggested:** authorize **only** pushing this reviewed patch to `jarv/metacog-v02` and observing the modified-commit CI run. No approval is inferred for `main`, new tags, PyPI, external MCP servers, or paid provider calls.

## Rollback and audit trail

Source ZIP is generated from the patched source tree. The sibling unified diff can be reversed from the source baseline with `patch -R -p1 < metacog-v0.2.0-hardening.patch` when paths/working directory match. Alternatively restore baseline `6320f401436eb090cf3098c1d25923c4522e48a4` in a new checkout. In all cases, preserve existing SQLite memory files before any manual recovery; the graph schema has not been destructively migrated. The existing `HANDOFF_CHANGELOG.md` retains the baseline entry below this new entry.

## External standards consulted (context, not proof of code execution)

- Anthropic [Structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs): JSON schema and explicit `refusal`/`max_tokens` stop handling.
- Model Context Protocol [2026-07-28 tools specification](https://modelcontextprotocol.io/specification/2026-07-28/server/tools): tool errors, structured content, output validation.
- MCP Python SDK [Client API](https://py.sdk.modelcontextprotocol.io/client/): illustrates snake_case result bindings. Only synthetic adapter tests used for these aliases; official newer SDK execution was not attempted.
