# Evidence-first upgrade review (2026-12-25)

## Purpose and boundary

A short open-source roundup published on 2026-12-21 suggested several architectural patterns: contracts and proof obligations, isolated desktop automation, scope-limited security evaluation, trace-based diagnostics, reviewable editable output, and agent observability. A roundup is a discovery lead, not independent validation.

This change adds **one opt-in read-only advisory module**: `metacog_agent.evidence_gate`. It is deliberately not wired to agent execution, model tools, approval issuance, automatic self-evolution, CI promotion, installer hooks or network requests. No internal workspace configuration or third-party code is installed.

## Source triage

- [Rattle](https://github.com/anthropics/rattle): formal contract and proof concepts are relevant, but its upstream README labels it research and not for production. No language migration.
- [NVIDIA NOCA](https://github.com/NVIDIA/NOCA): sandbox + separate target machine + auditable actions are useful design patterns. No VM provisioning or host computer control in this change.
- Other showcased projects (desktop automation, offensive-security assessment, motion/video generation, resource histories, local meeting notes, editable social content, best-practice collections, and agent visualization) need license, provenance, platform, privacy, resource, and security assessment before any executable integration. No third-party binary or skill imported.

## Advisory contract

`assess_upgrade()` requires externally supplied, independently audited evidence and six booleans: baseline tests, candidate tests, security checks, baseline preservation, independent review, human approval. It returns `BLOCKED` with reasons unless all are true and a claimed primary source plus separately hosted independent corroboration exist. The positive label `ELIGIBLE_FOR_REVIEW` is **not** a deployment or merge authorization.

`verified=True` means **the caller asserts verification**. The module does not fetch or authenticate URLs, check signatures, execute tests, determine source legitimacy, or establish origin independence beyond hostname comparison. A malicious caller can lie; never expose this helper as an enforcement boundary. Production enforcement remains in the existing guardrail, operator-only approvals, remote CI and branch rules.

## Risk and rollback

- Existing public API and runtime behavior are unchanged; the addition is opt-in.
- No extra dependencies, network I/O, environment access, filesystem access or subprocess execution.
- 13 candidate-focused local tests passed before PR creation; remote all-suite and CI must be verified separately.
- Rollback: revert the PR; there is no schema/data migration.
- Further work: signed provenance attestations, genuine isolated computer-use acceptance tests, and integration only behind separate owner-reviewed PRs.
