"""Safety gate: tier escalation, approval, dry-run and budget enforcement."""

from __future__ import annotations

from metacog_agent.guardrail import (
    Budget,
    Decision,
    Guardrail,
    GuardrailPolicy,
    RiskAssessor,
)
from metacog_agent.models import Risk
from metacog_agent.tools import Sandbox, SideEffect, ToolSpec


def _spec(name: str = "write_text", risk: Risk = Risk.MEDIUM, side: SideEffect = SideEffect.WRITE) -> ToolSpec:
    return ToolSpec(name=name, fn=lambda ctx, args: None, risk=risk, side_effect=side)


def _gate(risk=Risk.MEDIUM, side=SideEffect.WRITE, confidence=0.9, policy=None, args=None, sandbox=None):
    guardrail = Guardrail(policy or GuardrailPolicy(), sandbox=sandbox)
    budget = Budget()
    return guardrail.gate(
        _spec(risk=risk, side=side), args or {"path": "out.md"}, confidence=confidence, budget=budget
    )


def test_low_risk_high_confidence_is_allowed():
    decision = _gate(risk=Risk.LOW, side=SideEffect.READ, confidence=0.8, args={"path": "in.txt"})
    assert decision.decision is Decision.ALLOW
    assert decision.risk is Risk.LOW


def test_medium_risk_low_confidence_asks():
    decision = _gate(risk=Risk.MEDIUM, confidence=0.4)
    assert decision.decision is Decision.ASK
    assert any("medium risk" in reason for reason in decision.reasons)


def test_high_risk_always_asks_even_with_high_confidence():
    decision = _gate(risk=Risk.HIGH, side=SideEffect.EXTERNAL, confidence=0.99, args={"url": "https://x"})
    assert decision.decision is Decision.ASK


def test_critical_action_is_denied_by_default():
    decision = _gate(risk=Risk.CRITICAL, side=SideEffect.DESTRUCTIVE, confidence=0.99)
    assert decision.decision is Decision.DENY


def test_critical_action_allowed_with_explicit_override():
    policy = GuardrailPolicy(allow_critical=True, blocked_tools=frozenset(), min_confidence=0.5)
    decision = _gate(risk=Risk.CRITICAL, side=SideEffect.DESTRUCTIVE, confidence=0.99, policy=policy)
    assert decision.decision is not Decision.DENY


def test_blocked_tool_is_denied_before_risk():
    policy = GuardrailPolicy(blocked_tools=frozenset({"write_text"}))
    decision = _gate(risk=Risk.LOW, side=SideEffect.READ, confidence=0.99, policy=policy)
    assert decision.decision is Decision.DENY
    assert "blocked by policy" in decision.reasons[0]


def test_confidence_below_hard_floor_is_denied():
    decision = _gate(risk=Risk.LOW, side=SideEffect.READ, confidence=0.1)
    assert decision.decision is Decision.DENY
    assert "hard floor" in decision.reasons[-1]


def test_budget_exhaustion_denies_action():
    policy = GuardrailPolicy(max_steps=0)
    guardrail = Guardrail(policy)
    decision = guardrail.gate(_spec(), {"path": "x"}, confidence=0.9, budget=Budget(max_steps=0))
    assert decision.decision is Decision.DENY
    assert "budget" in decision.reasons[0]


def test_path_escape_escalates_risk_to_critical(tmp_path):
    assessor = RiskAssessor(Sandbox(tmp_path))
    risk, score, reasons = assessor.assess(_spec(), {"path": "../../etc/passwd"})
    assert risk is Risk.CRITICAL
    assert any("outside the sandbox" in reason for reason in reasons)


def test_dry_run_lowers_mutation_risk(tmp_path):
    assessor = RiskAssessor(Sandbox(tmp_path))
    normal_risk, normal_score, _ = assessor.assess(_spec(), {"path": "x.txt"})
    dry_risk, dry_score, reasons = assessor.assess(_spec(), {"path": "x.txt"}, dry_run=True)
    assert dry_score < normal_score
    assert any("dry run" in reason for reason in reasons)


def test_overwriting_existing_file_raises_score(tmp_path):
    (tmp_path / "existing.md").write_text("x", encoding="utf-8")
    assessor = RiskAssessor(Sandbox(tmp_path))
    _, fresh_score, _ = assessor.assess(_spec(), {"path": "new.md"})
    _, overwrite_score, reasons = assessor.assess(_spec(), {"path": "existing.md"})
    assert overwrite_score > fresh_score
    assert any("overwrites" in reason for reason in reasons)


def test_gate_ignores_tool_args_in_approval_request(tmp_path):
    guardrail = Guardrail(GuardrailPolicy(), sandbox=Sandbox(tmp_path))
    budget = Budget()
    decision = guardrail.gate(_spec(), {"path": "x.md"}, confidence=0.4, budget=budget, goal="write x")
    request = guardrail.request_approval(_spec(), {"path": "x.md"}, decision, goal="write x")
    assert request.tool == "write_text"
    assert request.goal == "write x"
    assert "approval needed" in request.describe()
