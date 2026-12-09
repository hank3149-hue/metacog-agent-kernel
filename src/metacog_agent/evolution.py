"""Scoped evolutionary feedback, promotion gating, and overlay composition.

Implements key evolutionary-harness principles inside ``metacog-agent-kernel``:

1. **Separate self-improvement proposal from self-promotion (G11)**:
   An agent may propose ``execution-local`` or ``project`` evolution candidates
   backed by observed ``run_ids`` and ``counterexamples``, but promotion to
   ``domain`` requires multi-run evidence and promotion to ``core`` is blocked
   without explicit human/operator approval.
2. **Compose Core -> Domain -> Project overlays without silent overrides (G08)**:
   Conflicting rule/eval definitions raise ``OverlayConflictError`` rather than
   silently overwriting via last-write-wins, and restrictions can only narrow,
   never silently widen.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from .ledger import EvidenceLedger, validate_stable_id

__all__ = [
    "EvolutionCandidate",
    "EvolutionError",
    "EvolutionScope",
    "OverlayConflictError",
    "OverlayPolicy",
    "PromotionDeniedError",
    "PromotionGate",
    "compose_overlays",
    "derive_candidate_from_run",
]

VALID_SCOPES = ("execution-local", "project", "domain", "core")


class EvolutionError(Exception):
    """Base error for evolutionary feedback and overlay composition."""


class PromotionDeniedError(EvolutionError):
    """Raised when promotion evidence or authority requirements are not met."""


class OverlayConflictError(EvolutionError):
    """Raised when composing overlays detects conflicting meanings or weakened restrictions."""

    def __init__(self, conflicts: Sequence[str]) -> None:
        self.conflicts = list(conflicts)
        super().__init__("; ".join(self.conflicts))


class EvolutionScope:
    EXECUTION_LOCAL = "execution-local"
    PROJECT = "project"
    DOMAIN = "domain"
    CORE = "core"


@dataclass(frozen=True)
class EvolutionCandidate:
    """An evidence-backed improvement proposal derived from actual execution."""

    candidate_id: str
    scope: str
    hypothesis: str
    counterexamples: tuple[str, ...]
    run_ids: tuple[str, ...]
    expected_improvement: str = ""
    target_snapshot: dict[str, Any] | None = None
    disposition: str = "local_proposal_only"

    def __post_init__(self) -> None:
        validate_stable_id(self.candidate_id, "candidate_id")
        if self.scope not in VALID_SCOPES:
            raise EvolutionError(f"Unknown evolution scope: {self.scope!r}")
        if not isinstance(self.hypothesis, str) or not self.hypothesis.strip():
            raise EvolutionError("Evolution candidate requires a nonempty causal hypothesis")
        if not self.run_ids:
            raise EvolutionError("Evolution candidate requires at least one observed run_id")
        for rid in self.run_ids:
            validate_stable_id(rid, "run_id")
        if not self.counterexamples:
            raise EvolutionError("Evolution candidate requires at least one counterexample or failure cue")

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "scope": self.scope,
            "hypothesis": self.hypothesis,
            "counterexamples": list(self.counterexamples),
            "run_ids": list(self.run_ids),
            "expected_improvement": self.expected_improvement,
            "target_snapshot": self.target_snapshot,
            "disposition": self.disposition,
        }


class PromotionGate:
    """Enforces scope-appropriate evidence and human authority for candidate promotion."""

    @staticmethod
    def evaluate(
        candidate: EvolutionCandidate,
        *,
        target_scope: str,
        human_approved: bool = False,
        operator_id: str | None = None,
        distinct_domains: int = 1,
    ) -> dict[str, Any]:
        if target_scope not in VALID_SCOPES:
            raise EvolutionError(f"Unknown target_scope: {target_scope!r}")
        src_idx = VALID_SCOPES.index(candidate.scope)
        dst_idx = VALID_SCOPES.index(target_scope)
        if dst_idx <= src_idx:
            raise PromotionDeniedError(
                f"Target scope {target_scope!r} must be higher than current scope {candidate.scope!r}"
            )

        if target_scope == EvolutionScope.DOMAIN and len(set(candidate.run_ids)) < 2:
            raise PromotionDeniedError(
                "Promotion to 'domain' requires evidence from at least 2 distinct observed runs"
            )

        if target_scope == EvolutionScope.CORE:
            if distinct_domains < 2:
                raise PromotionDeniedError(
                    "Promotion to 'core' requires independent evidence across at least 2 domains"
                )
            if not human_approved or not operator_id or not str(operator_id).strip():
                raise PromotionDeniedError(
                    "Promotion to 'core' requires explicit human_approved=True and operator_id; self-promotion blocked"
                )

        return {
            "approved": True,
            "candidate_id": candidate.candidate_id,
            "from_scope": candidate.scope,
            "to_scope": target_scope,
            "human_approved": bool(human_approved),
            "operator_id": operator_id,
        }

    @classmethod
    def promote(
        cls,
        ledger: EvidenceLedger,
        candidate: EvolutionCandidate,
        *,
        target_scope: str,
        operation_key: str,
        human_approved: bool = False,
        operator_id: str | None = None,
        distinct_domains: int = 1,
        reason: str = "",
    ) -> dict[str, Any]:
        decision = cls.evaluate(
            candidate,
            target_scope=target_scope,
            human_approved=human_approved,
            operator_id=operator_id,
            distinct_domains=distinct_domains,
        )
        ev = ledger.record_promotion(
            candidate_id=candidate.candidate_id,
            target_scope=target_scope,
            operator_id=operator_id,
            human_approved=human_approved,
            operation_key=operation_key,
            reason=reason,
        )
        return {**decision, "event_seq": ev.seq, "event_hash": ev.hash}


@dataclass(frozen=True)
class OverlayPolicy:
    """Declarative layer in Core -> Domain -> Project composition."""

    layer: str
    version: str = "1.0"
    rules: Mapping[str, Any] = field(default_factory=dict)
    tools: tuple[str, ...] = ()
    evals: Mapping[str, Any] = field(default_factory=dict)
    restrictions: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.layer not in {"core", "domain", "project"}:
            raise EvolutionError(f"Invalid overlay layer: {self.layer!r}")


def compose_overlays(base: OverlayPolicy, *overlays: OverlayPolicy) -> OverlayPolicy:
    """Compose overlays onto *base* while rejecting conflicting meanings or relaxed restrictions."""
    rules = dict(base.rules)
    tools = list(dict.fromkeys(base.tools))
    evals = dict(base.evals)
    restrictions = dict(base.restrictions)
    conflicts: list[str] = []

    for ov in overlays:
        for k, v in ov.rules.items():
            if k in rules and rules[k] != v:
                conflicts.append(f"rule conflict on {k!r}: {rules[k]!r} vs {v!r} ({ov.layer})")
            else:
                rules[k] = v

        for t in ov.tools:
            if t not in tools:
                tools.append(t)

        for k, v in ov.evals.items():
            if k in evals and evals[k] != v:
                conflicts.append(f"eval conflict on {k!r}: {evals[k]!r} vs {v!r} ({ov.layer})")
            else:
                evals[k] = v

        for k, v in ov.restrictions.items():
            if k in restrictions and restrictions[k] != v:
                # Restrictions can only narrow (e.g., True > False for deny flags, or smaller numeric limits)
                prev = restrictions[k]
                if isinstance(prev, bool) and isinstance(v, bool):
                    if prev is True and v is False:
                        conflicts.append(f"restriction weakened on {k!r}: True -> False ({ov.layer})")
                    else:
                        restrictions[k] = prev or v
                elif isinstance(prev, (int, float)) and isinstance(v, (int, float)) and not isinstance(prev, bool):
                    if v > prev:
                        conflicts.append(f"restriction limit relaxed on {k!r}: {prev} -> {v} ({ov.layer})")
                    else:
                        restrictions[k] = min(prev, v)
                else:
                    conflicts.append(f"restriction conflict on {k!r}: {prev!r} vs {v!r} ({ov.layer})")
            else:
                restrictions[k] = v

    if conflicts:
        raise OverlayConflictError(conflicts)

    final_layer = overlays[-1].layer if overlays else base.layer
    return OverlayPolicy(
        layer=final_layer,
        version=f"{base.version}+" + "+".join(o.version for o in overlays) if overlays else base.version,
        rules=rules,
        tools=tuple(tools),
        evals=evals,
        restrictions=restrictions,
    )


def derive_candidate_from_run(result: Any) -> EvolutionCandidate | None:
    """Propose an execution-local EvolutionCandidate when a KernelResult shows failure or friction."""
    outcome_val = getattr(result.outcome, "value", str(result.outcome))
    blocked_or_failed = [
        a for a in getattr(result, "actions", ())
        if not getattr(a, "ok", False) or getattr(a, "denied", False)
    ]
    needs_proposal = (
        outcome_val != "success"
        or float(getattr(result, "confidence", 1.0)) < 0.6
        or bool(blocked_or_failed)
    )
    if not needs_proposal:
        return None

    counterexamples: list[str] = []
    if getattr(result, "stopped_reason", None):
        counterexamples.append(f"stopped:{result.stopped_reason}")
    for act in blocked_or_failed[:5]:
        tool_name = getattr(getattr(act, "step", None), "tool", "unknown")
        node_id = getattr(act, "node_id", "step")
        reason = getattr(act, "error", None) or tool_name
        counterexamples.append(f"{node_id}:{tool_name}:{reason}")
    if not counterexamples:
        counterexamples.append(f"low_confidence:{getattr(result, 'confidence', 0.0):.2f}")

    hypothesis = (
        f"Intent '{getattr(result, 'intent', 'unknown')}' encountered {outcome_val}; "
        "refine precondition checks or tool selection before execution."
    )
    return EvolutionCandidate(
        candidate_id=f"cand-{result.run_id}",
        scope=EvolutionScope.EXECUTION_LOCAL,
        hypothesis=hypothesis,
        counterexamples=tuple(counterexamples),
        run_ids=(str(result.run_id),),
        expected_improvement="Reduce blocked/failed steps and raise verified confidence.",
    )
