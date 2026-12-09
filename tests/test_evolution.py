"""Tests for scoped evolution gating, overlay composition, and CLI ledger/evolve commands."""

from __future__ import annotations

import json
import pytest

from metacog_agent import (
    EvidenceLedger,
    EvolutionCandidate,
    EvolutionScope,
    KernelConfig,
    MetacogKernel,
    OverlayConflictError,
    OverlayPolicy,
    PromotionDeniedError,
    PromotionGate,
    Sandbox,
    compose_overlays,
)
from metacog_agent.cli import main as cli_main


def test_promotion_gate_separates_proposal_from_self_promotion(tmp_path):
    with EvidenceLedger(tmp_path / "evo.sqlite") as ledger:
        ledger.record_run_start(run_id="r1", subject="t", operation_key="k1", request_digest="1" * 64)
        ledger.record_run_finish(run_id="r1", subject="t", outcome="failure", passed=False)
        ledger.record_run_start(run_id="r2", subject="t", operation_key="k2", request_digest="2" * 64)
        ledger.record_run_finish(run_id="r2", subject="t", outcome="failure", passed=False)

        cand = EvolutionCandidate(
            candidate_id="cand-1",
            scope=EvolutionScope.EXECUTION_LOCAL,
            hypothesis="Pre-check target existence before read",
            counterexamples=("step1:read:missing",),
            run_ids=("r1", "r2"),
        )
        ledger.record_candidate(cand.to_dict(), operation_key="rec-cand-1")

        # Self-promotion to core without human approval MUST fail
        with pytest.raises(PromotionDeniedError, match="human_approved"):
            PromotionGate.promote(
                ledger,
                cand,
                target_scope=EvolutionScope.CORE,
                operation_key="prom-core-fail",
                human_approved=False,
                distinct_domains=2,
            )

        # Single-domain evidence cannot promote to core even with human approval
        with pytest.raises(PromotionDeniedError, match="2 domains"):
            PromotionGate.promote(
                ledger,
                cand,
                target_scope=EvolutionScope.CORE,
                operation_key="prom-core-domain-fail",
                human_approved=True,
                operator_id="hank",
                distinct_domains=1,
            )

        # Domain promotion succeeds with >=2 runs
        dom_res = PromotionGate.promote(
            ledger,
            cand,
            target_scope=EvolutionScope.DOMAIN,
            operation_key="prom-dom-1",
        )
        assert dom_res["approved"] is True
        assert dom_res["to_scope"] == EvolutionScope.DOMAIN

        # Core promotion succeeds with multi-domain evidence + explicit human approval
        core_res = PromotionGate.promote(
            ledger,
            cand,
            target_scope=EvolutionScope.CORE,
            operation_key="prom-core-ok",
            human_approved=True,
            operator_id="hank",
            distinct_domains=2,
            reason="Verified across coding and research domains",
        )
        assert core_res["approved"] is True
        assert core_res["to_scope"] == EvolutionScope.CORE


def test_overlay_composition_detects_conflicts_and_relaxation():
    core = OverlayPolicy(
        layer="core",
        rules={"require_evidence": True},
        tools=("read_file",),
        restrictions={"allow_external_write": False, "max_steps": 12},
    )
    domain = OverlayPolicy(
        layer="domain",
        rules={"domain_mode": "research"},
        tools=("search",),
        restrictions={"max_steps": 8},  # narrowing is allowed
    )
    composed = compose_overlays(core, domain)
    assert composed.rules["require_evidence"] is True
    assert composed.rules["domain_mode"] == "research"
    assert composed.tools == ("read_file", "search")
    assert composed.restrictions["max_steps"] == 8

    # Conflicting rule meaning must NOT silently overwrite
    bad_rule = OverlayPolicy(layer="project", rules={"require_evidence": False})
    with pytest.raises(OverlayConflictError, match="rule conflict"):
        compose_overlays(composed, bad_rule)

    # Relaxing a restriction must fail
    bad_restrict = OverlayPolicy(layer="project", restrictions={"max_steps": 20})
    with pytest.raises(OverlayConflictError, match="restriction limit relaxed"):
        compose_overlays(composed, bad_restrict)


def test_auto_propose_evolution_and_cli(tmp_path, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    ledger_path = tmp_path / "cli_ledger.sqlite"
    mem_path = tmp_path / "cli_mem.sqlite"

    # Run via CLI with missing file so kernel records friction and proposes candidate
    rc = cli_main([
        "run",
        "Read missing_file.txt",
        "--workspace", str(ws),
        "--memory", str(mem_path),
        "--ledger", str(ledger_path),
        "--operation-key", "cli-op-1",
        "--auto-propose-evolution",
        "--json",
    ])
    assert rc in (0, 1)
    out = json.loads(capsys.readouterr().out)
    assert out["derived_state"] is not None

    # Verify ledger via CLI
    rc_v = cli_main(["ledger", "verify", "--ledger", str(ledger_path)])
    assert rc_v == 0
    v_out = json.loads(capsys.readouterr().out)
    assert v_out["ok"] is True

    # Inspect evolution candidates via CLI
    rc_e = cli_main(["evolve", "list", "--ledger", str(ledger_path)])
    assert rc_e == 0
    e_out = json.loads(capsys.readouterr().out)
    assert "candidates" in e_out
