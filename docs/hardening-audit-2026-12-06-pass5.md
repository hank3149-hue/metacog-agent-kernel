# Fifth-pass independent evidence and privacy hardening (0.2.2.dev1)

Source of truth: public main commit 442043516edf8bf460bba6d15c1d76fbeb2948f2 (retrieved 2026-12-06). Earlier source distribution was obtained from GitHub Actions run 47535551688, not reconstructed from memory. All tests use synthetic examples. No private prompt corpus, personal instruction documents, names of private tools or personal assistant configuration text are included.

## Executive decision

A successful checkout CI is not sufficient evidence of source-distribution test reproducibility; a successful tool verdict alone cannot certify an observed failed action; scanning only historical filenames does not establish historical content privacy. Keep model candidates separate from executable tool authority, and keep private reference corpora outside the repository.

## Fail-first findings

| ID | Previous failure | Remediation |
| --- | --- | --- |
| P5-01 | GitHub-produced sdist omitted tests/conftest.py: extracted archive gave 372 passed, 1 skipped, 19 pytest setup errors | Include fixture in MANIFEST and execute full tests from extracted sdist within distribution CI |
| P5-02 | Critic exception escaped kernel.run after successful write, bypassing rollback and episode | Classify exception by type without echoing payload, halt and preserve failure accounting/rollback |
| P5-03 | Replanner exception escaped after write | Contain exception; halt, roll back and consolidate failure |
| P5-04 | Custom critic claimed success even when action record showed a failed tool | Independently reject success if action failed or evidence is inadequate |
| P5-05 | NaN critic score was not rejected | Require typed boolean and finite [0,1] score |
| P5-06 | Embedded instruction definition below an innocuous heading passed previous header-only scanner | Check generic definition-like YAML structures anywhere in text |
| P5-07 | Historical filename checks missed previously committed definition body later deleted from HEAD | Inspect reachable historical blob content and commit-message bodies |
| P5-08 | Caller-supplied recorded_at could put late knowledge into earlier as_of results | Add operator-clock ingest methods and append-only, as-of-aware evidence retraction |

The history tests use only wholly invented short text, not any user's stored private instructions. No private corpus is embedded in CI. Optional --private-reference-dir must point to an external location; content fingerprints remain in memory and are not uploaded, printed or committed. Detection limitations include short, paraphrased, binary, encrypted or otherwise unrecognized content, unreachable Git objects, remote clones and any unprovided private references. Full confidence in the absence of all historic disclosures is not achievable through pattern checks alone. No Git history was rewritten.

## SNM (qualitative dependency graph)

Historical error path A:
  unreliable critic verdict -> wrong success report -> memory reinforcement -> future bad decision
Correction:
  observed tool records -> independent verdict validation -> fail-closed stop/rollback.

Historical error path B:
  copied instruction-like source -> later deletion from HEAD -> reachable historical blob -> uncontrolled disclosure
Correction:
  current tree scan + historical reachable blob/message scan + optional local-only external reference overlap check.

No edge in this scenario model represents an empirically estimated causal probability.

## 4D ontology and evidence

- Structure: kernel action record and permission checks are separate from model, planner and custom critic claims.
- Time: occurred_at is not recorded_at. Ingestion accepts a trusted operator clock; retractions are separate durable records applied only at/after their recorded timestamp.
- Perspective: checkout CI, shipped sdist CI, local run, actual system operation and human approval are distinct sources of authority.
- Direction: success must trace back to completed actions and success criteria. Privacy claims must trace to actual inspected historical content, not paths alone.

## NPU state

Only capability inventory is available. No physical accelerator executed a model. Device throughput, latency, quantization accuracy, fallback behavior, memory and energy remain UNVERIFIED.

## Verification and safe release boundary

Baseline source sdist: 372 passed, 1 skipped, 19 fixture setup errors.
Baseline original source with shared fixture: 391 passed, 1 skipped.
Local candidate: 405 passed, 1 skipped, ordinary and socket-blocked runs.
Local extracted new sdist: 405 passed, 1 skipped.
No live paid LLM, production MCP execution, external credential use, actual NPU inference, history rewriting, tag or PyPI publishing.

Reproduce:
  python -m pip install '.[dev,release]'
  python -m pytest -q -o addopts=''
  python scripts/offline_pytest_guard.py -q -o addopts=''
  python scripts/check_repository_hygiene.py --history
  python -m build
  python -m twine check --strict dist/*

Remote CI and merge must be checked against the actual new commit before claiming completion; earlier success is not transferable.

Rollback: revert the exact merge commit with a NEW commit (git revert -m 1 MERGE_SHA); do not force-push main. A previously written temporal retraction is persistent data and is not silently destroyed by a source rollback.
