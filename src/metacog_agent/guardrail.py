"""Pre-action safety gate: risk tiers, approval escalation and execution budgets.

Nothing in the kernel executes a tool directly. Every call becomes a
``GateRequest``; the guardrail returns ALLOW, ASK or DENY with reasons that are
written into the run trace, so a human can audit why an action happened.
"""

from __future__ import annotations

from copy import deepcopy

import time
import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Protocol

from .models import Risk
from .tools import Sandbox, SideEffect, ToolSpec

__all__ = [
    "ApprovalRequest",
    "Approver",
    "Budget",
    "Decision",
    "GateDecision",
    "Guardrail",
    "GuardrailPolicy",
    "RiskAssessor",
]


class Decision(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass
class ApprovalRequest:
    """Everything a human (or an auto-approver) needs to judge one action."""

    tool: str
    args: dict[str, Any]
    risk: Risk
    risk_score: float
    confidence: float
    reasons: list[str]
    goal: str = ""
    dry_run: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "args": deepcopy(self.args),
            "risk": self.risk.value,
            "risk_score": round(self.risk_score, 3),
            "confidence": round(self.confidence, 3),
            "reasons": list(self.reasons),
            "goal": self.goal,
            "dry_run": self.dry_run,
        }

    def describe(self) -> str:
        lines = [
            f"approval needed: {self.tool}",
            f"  risk={self.risk.value.upper()} ({self.risk_score:.2f})  confidence={self.confidence:.2f}",
            f"  args={self.args}",
        ]
        lines.extend(f"  - {reason}" for reason in self.reasons)
        return "\n".join(lines)


class Approver(Protocol):
    def __call__(self, request: ApprovalRequest) -> bool: ...


def deny_all(_: ApprovalRequest) -> bool:
    """Default approver: anything that needs a human is refused."""
    return False


def approve_all(_: ApprovalRequest) -> bool:
    """Auto-approver for tests, demos and ``--yes`` runs."""
    return True


@dataclass(frozen=True)
class GuardrailPolicy:
    """Thresholds that decide when the kernel may act on its own."""

    min_confidence: float = 0.55
    hard_min_confidence: float = 0.30
    allow_critical: bool = False
    blocked_tools: frozenset[str] = frozenset({"remove_path"})
    max_steps: int = 12
    max_tool_calls: int = 20
    max_seconds: float = 30.0
    max_tokens: int = 20_000
    max_consecutive_failures: int = 2
    dry_run: bool = False

    def __post_init__(self) -> None:
        # Reject numeric NaN and truthy text booleans at the policy authority
        # boundary; both can otherwise invert safety decisions.
        for key in ("min_confidence", "hard_min_confidence"):
            value = getattr(self, key)
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or not 0 <= value <= 1):
                raise ValueError(f"invalid guardrail threshold: {key}")
        if self.hard_min_confidence > self.min_confidence:
            raise ValueError("hard_min_confidence cannot exceed min_confidence")
        for key in ("allow_critical", "dry_run"):
            if type(getattr(self, key)) is not bool:
                raise ValueError(f"invalid boolean policy flag: {key}")
        if (isinstance(self.blocked_tools, (str, bytes))
                or not isinstance(self.blocked_tools, (set, frozenset))
                or not all(isinstance(name, str) and name for name in self.blocked_tools)):
            raise ValueError("blocked_tools must be a set of nonempty tool names")
        # Accept a set at construction for compatibility, but store only an
        # immutable capability denylist so it cannot be edited after validation.
        object.__setattr__(self, "blocked_tools", frozenset(self.blocked_tools))
        for key in ("max_steps", "max_tool_calls", "max_tokens"):
            value = getattr(self, key)
            if type(value) is not int or value < 0:
                raise ValueError(f"invalid policy budget: {key}")
        if type(self.max_consecutive_failures) is not int or self.max_consecutive_failures < 1:
            raise ValueError("max_consecutive_failures must be positive")
        if (isinstance(self.max_seconds, bool) or not isinstance(self.max_seconds, (int, float))
                or not math.isfinite(self.max_seconds) or self.max_seconds < 0):
            raise ValueError("max_seconds must be finite and nonnegative")

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_confidence": self.min_confidence,
            "hard_min_confidence": self.hard_min_confidence,
            "allow_critical": self.allow_critical,
            "blocked_tools": sorted(self.blocked_tools),
            "max_steps": self.max_steps,
            "max_tool_calls": self.max_tool_calls,
            "max_seconds": self.max_seconds,
            "max_tokens": self.max_tokens,
            "max_consecutive_failures": self.max_consecutive_failures,
            "dry_run": self.dry_run,
        }


@dataclass
class GateDecision:
    decision: Decision
    risk: Risk
    risk_score: float
    confidence: float
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision.value,
            "risk": self.risk.value,
            "risk_score": round(self.risk_score, 3),
            "confidence": round(self.confidence, 3),
            "reasons": list(self.reasons),
        }


@dataclass
class Budget:
    """Hard limits on one run: steps, tool calls, wall clock and tokens."""

    max_steps: int = 12
    max_tool_calls: int = 20
    max_seconds: float = 30.0
    max_tokens: int = 20_000
    steps: int = 0
    tool_calls: int = 0
    tokens: int = 0
    started: float = field(default_factory=time.perf_counter)

    def __post_init__(self) -> None:
        for key in ("max_steps", "max_tool_calls", "max_tokens", "steps", "tool_calls", "tokens"):
            value = getattr(self, key)
            if type(value) is not int or value < 0:
                raise ValueError(f"invalid budget counter or limit: {key}")
        if (isinstance(self.max_seconds, bool) or not isinstance(self.max_seconds, (int, float))
                or not math.isfinite(self.max_seconds) or self.max_seconds < 0):
            raise ValueError("max_seconds must be finite and nonnegative")
        if (isinstance(self.started, bool) or not isinstance(self.started, (int, float))
                or not math.isfinite(self.started)):
            raise ValueError("budget started clock must be finite")

    @property
    def elapsed(self) -> float:
        return time.perf_counter() - self.started

    def stop_reason(self) -> str | None:
        # Budget is mutable by design (usage counters); validate again at the
        # authority boundary to catch cap/counter drift after initialization.
        for key in ("max_steps", "max_tool_calls", "max_tokens", "steps", "tool_calls", "tokens"):
            value = getattr(self, key)
            if type(value) is not int or value < 0:
                return "invalid budget state"
        if (isinstance(self.max_seconds, bool) or not isinstance(self.max_seconds, (int, float))
                or not math.isfinite(self.max_seconds) or self.max_seconds < 0
                or isinstance(self.started, bool) or not isinstance(self.started, (int, float))
                or not math.isfinite(self.started)):
            return "invalid budget state"
        if self.steps >= self.max_steps:
            return f"step budget exhausted ({self.steps}/{self.max_steps})"
        if self.tool_calls >= self.max_tool_calls:
            return f"tool-call budget exhausted ({self.tool_calls}/{self.max_tool_calls})"
        if self.tokens >= self.max_tokens:
            return f"token budget exhausted ({self.tokens}/{self.max_tokens})"
        if self.elapsed >= self.max_seconds:
            return f"time budget exhausted ({self.elapsed:.2f}s/{self.max_seconds:g}s)"
        return None

    def spend_tokens(self, count: int) -> None:
        if type(count) is not int or count < 0:
            raise ValueError("token expenditure must be a nonnegative integer")
        self.tokens += count

    def to_dict(self) -> dict[str, Any]:
        return {
            "steps": self.steps,
            "max_steps": self.max_steps,
            "tool_calls": self.tool_calls,
            "max_tool_calls": self.max_tool_calls,
            "tokens": self.tokens,
            "max_tokens": self.max_tokens,
            "elapsed_s": round(self.elapsed, 3),
            "max_seconds": self.max_seconds,
        }


class RiskAssessor:
    """Turns (tool, arguments, sandbox) into a risk tier with explanations."""

    def __init__(self, sandbox: Sandbox | None = None) -> None:
        self.sandbox = sandbox

    def assess(
        self, spec: ToolSpec, args: dict[str, Any], *, dry_run: bool = False
    ) -> tuple[Risk, float, list[str]]:
        score = spec.risk.score
        reasons = [f"tool '{spec.name}' declares {spec.side_effect.value} side effect ({spec.risk.value})"]

        path = args.get("path")
        if isinstance(path, str) and path:
            if self.sandbox is not None:
                try:
                    target = self.sandbox.resolve(path)
                except Exception:  # noqa: BLE001 - any resolution failure is a red flag
                    score = max(score, Risk.CRITICAL.score)
                    reasons.append(f"path '{path}' resolves outside the sandbox")
                else:
                    if spec.side_effect in (SideEffect.WRITE, SideEffect.DESTRUCTIVE) and target.exists():
                        score += 0.08
                        reasons.append("target already exists; this call overwrites it")

        text = args.get("text")
        if isinstance(text, str) and len(text) > 20_000:
            score += 0.10
            reasons.append("payload larger than 20 KB")

        url = args.get("url")
        if isinstance(url, str) and url.startswith("http://"):
            score += 0.05
            reasons.append("plaintext HTTP destination")

        if dry_run and spec.side_effect in (SideEffect.WRITE, SideEffect.DESTRUCTIVE, SideEffect.EXTERNAL):
            score -= 0.25
            reasons.append("dry run: the call reports intent without mutating state")

        score = min(1.0, max(0.0, score))
        return Risk.from_score(score), round(score, 3), reasons


class Guardrail:
    """Combines budget, risk and confidence into one decision per action."""

    def __init__(
        self,
        policy: GuardrailPolicy | None = None,
        *,
        sandbox: Sandbox | None = None,
        approver: Approver | None = None,
    ) -> None:
        self.policy = policy or GuardrailPolicy()
        self.assessor = RiskAssessor(sandbox)
        self.approver: Approver = approver or deny_all

    def gate(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        *,
        confidence: float,
        budget: Budget,
        goal: str = "",
        dry_run: bool | None = None,
    ) -> GateDecision:
        dry = self.policy.dry_run if dry_run is None else dry_run
        # A NaN comparison is always false: without this check, NaN/inf
        # confidence can bypass the hard floor and grant an ALLOW decision.
        if (isinstance(confidence, bool) or not isinstance(confidence, (int, float))
                or not math.isfinite(confidence) or not 0 <= confidence <= 1):
            return GateDecision(Decision.DENY, spec.risk, spec.risk.score, 0.0,
                                ["confidence must be a finite number in [0, 1]"])
        exhausted = budget.stop_reason()
        if exhausted:
            return GateDecision(
                Decision.DENY, Risk.LOW, 0.0, confidence, [f"budget: {exhausted}"]
            )
        if spec.name in self.policy.blocked_tools:
            return GateDecision(
                Decision.DENY,
                spec.risk,
                spec.risk.score,
                confidence,
                [f"tool '{spec.name}' is blocked by policy"],
            )

        risk, score, reasons = self.assessor.assess(spec, args, dry_run=dry)

        if risk is Risk.CRITICAL and not self.policy.allow_critical:
            reasons.append("critical actions require an explicit policy override")
            return GateDecision(Decision.DENY, risk, score, confidence, reasons)
        if confidence < self.policy.hard_min_confidence:
            reasons.append(
                f"confidence {confidence:.2f} is below the hard floor "
                f"{self.policy.hard_min_confidence:.2f}"
            )
            return GateDecision(Decision.DENY, risk, score, confidence, reasons)
        # An operator's allow_critical policy makes the risk *eligible* for
        # interactive review; it must never silently approve the action.
        if risk is Risk.CRITICAL:
            reasons.append("critical action requires explicit per-call approval")
            return GateDecision(Decision.ASK, risk, score, confidence, reasons)
        if risk is Risk.HIGH:
            reasons.append("high-risk action requires human approval")
            return GateDecision(Decision.ASK, risk, score, confidence, reasons)
        if risk is Risk.MEDIUM and confidence < self.policy.min_confidence:
            reasons.append(
                f"medium risk with confidence {confidence:.2f} < {self.policy.min_confidence:.2f}"
            )
            return GateDecision(Decision.ASK, risk, score, confidence, reasons)
        if confidence < self.policy.min_confidence:
            reasons.append(
                f"confidence {confidence:.2f} < {self.policy.min_confidence:.2f}; ask before acting"
            )
            return GateDecision(Decision.ASK, risk, score, confidence, reasons)

        reasons.append("within risk and confidence limits; allowed")
        return GateDecision(Decision.ALLOW, risk, score, confidence, reasons)

    def request_approval(
        self, spec: ToolSpec, args: dict[str, Any], decision: GateDecision, *, goal: str = ""
    ) -> ApprovalRequest:
        return ApprovalRequest(
            tool=spec.name,
            args=deepcopy(args),
            risk=decision.risk,
            risk_score=decision.risk_score,
            confidence=decision.confidence,
            reasons=list(decision.reasons),
            goal=goal,
            dry_run=self.policy.dry_run,
        )


def token_estimate(*parts: Any) -> int:
    """Rough token accounting (~4 characters per token) without a tokenizer."""
    total = 0
    for part in parts:
        if part is None:
            continue
        if not isinstance(part, str):
            import json

            part = json.dumps(part, ensure_ascii=False, default=str)
        total += max(1, len(part) // 4)
    return total


# Re-export for callers that only import from guardrail.
ApprovalCallable = Callable[[ApprovalRequest], bool]
