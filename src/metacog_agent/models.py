"""Shared data structures for the metacognitive agent kernel.

Every object is JSON-serialisable so a run can be traced, stored in episodic
memory, replayed, or shipped to another process without a schema library.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

__all__ = [
    "ActionRecord",
    "Critique",
    "Episode",
    "Lesson",
    "Outcome",
    "Plan",
    "Risk",
    "Stage",
    "Step",
    "utcnow",
]


def utcnow() -> str:
    """UTC timestamp with second precision (stable for tests and diffs)."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Stage(str, Enum):
    """The stages of the metacognitive loop.

    ``GATE`` sits between hypothesising and acting: no tool call happens
    without a decision from the guardrail.
    """

    OBSERVE = "observe"
    HYPOTHESIZE = "hypothesize"
    GATE = "gate"
    ACT = "act"
    VERIFY = "verify"
    CONSOLIDATE = "consolidate"


class Outcome(str, Enum):
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILURE = "failure"

    @property
    def reward(self) -> float:
        return {"success": 1.0, "partial": 0.4, "failure": 0.0}[self.value]


class Risk(str, Enum):
    """Action risk tiers used by the safety gate."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

    @property
    def score(self) -> float:
        return {"low": 0.15, "medium": 0.45, "high": 0.75, "critical": 0.95}[self.value]

    @classmethod
    def from_score(cls, score: float) -> "Risk":
        if score >= 0.85:
            return cls.CRITICAL
        if score >= 0.60:
            return cls.HIGH
        if score >= 0.30:
            return cls.MEDIUM
        return cls.LOW


@dataclass
class Step:
    """One intended action, produced by the planner and gated before execution."""

    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    rationale: str = ""
    origin: str = "plan"  # "plan" | "memory" | "recovery"

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "args": dict(self.args),
            "rationale": self.rationale,
            "origin": self.origin,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Step":
        return cls(
            tool=str(data.get("tool", "")),
            args=dict(data.get("args") or {}),
            rationale=str(data.get("rationale", "")),
            origin=str(data.get("origin", "plan")),
        )


@dataclass
class Plan:
    """A flat plan, kept for adapters and simple scripted planners."""

    hypothesis: str
    steps: list[Step] = field(default_factory=list)
    success_criteria: list[dict[str, Any]] = field(default_factory=list)
    confidence: float = 0.5
    risk: float = 0.0
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis": self.hypothesis,
            "steps": [s.to_dict() for s in self.steps],
            "success_criteria": [dict(c) for c in self.success_criteria],
            "confidence": round(self.confidence, 3),
            "risk": round(self.risk, 3),
            "notes": list(self.notes),
        }


@dataclass
class ActionRecord:
    """The result of actually executing (or refusing) one step."""

    step: Step
    ok: bool
    node_id: str = ""
    output: Any = None
    error: str | None = None
    denied: bool = False
    risk: str = "low"
    duration_ms: float = 0.0
    rolled_back: bool = False
    # Evidence integrity: a timeout or crash of an effectful tool does not mean
    # its effect was prevented, and a rollback attempt is not a rollback.
    side_effects_unknown: bool = False
    rollback_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.step.tool,
            "args": dict(self.step.args),
            "ok": self.ok,
            "denied": self.denied,
            "node_id": self.node_id,
            "output": _jsonable(self.output),
            "error": self.error,
            "risk": self.risk,
            "duration_ms": round(self.duration_ms, 2),
            "origin": self.step.origin,
            "rolled_back": self.rolled_back,
            "side_effects_unknown": self.side_effects_unknown,
            "rollback_error": self.rollback_error,
        }


@dataclass
class Critique:
    """The critic's judgement of a completed attempt, plus self-reflection."""

    ok: bool
    score: float
    reasons: list[str] = field(default_factory=list)
    failed_criteria: list[dict[str, Any]] = field(default_factory=list)
    suggestion: str | None = None
    reflection: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "score": round(self.score, 3),
            "reasons": list(self.reasons),
            "failed_criteria": [dict(c) for c in self.failed_criteria],
            "suggestion": self.suggestion,
            "reflection": self.reflection,
        }


@dataclass
class Lesson:
    """A distilled, reusable policy or skill extracted from experience."""

    key: str
    kind: str  # "policy" | "skill"
    trigger: str
    advice: str
    weight: float = 0.5
    successes: int = 0
    failures: int = 0
    last_seen: str = field(default_factory=utcnow)
    tags: list[str] = field(default_factory=list)
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def evidence(self) -> int:
        return self.successes + self.failures

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "trigger": self.trigger,
            "advice": self.advice,
            "weight": round(self.weight, 3),
            "successes": self.successes,
            "failures": self.failures,
            "evidence": self.evidence,
            "last_seen": self.last_seen,
            "tags": list(self.tags),
            "payload": dict(self.payload),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Lesson":
        return cls(
            key=str(data["key"]),
            kind=str(data.get("kind", "policy")),
            trigger=str(data.get("trigger", "")),
            advice=str(data.get("advice", "")),
            weight=float(data.get("weight", 0.5)),
            successes=int(data.get("successes", 0)),
            failures=int(data.get("failures", 0)),
            last_seen=str(data.get("last_seen", utcnow())),
            tags=list(data.get("tags") or []),
            payload=dict(data.get("payload") or {}),
        )


@dataclass
class Episode:
    """One completed run, stored as the unit of episodic memory."""

    id: str
    goal: str
    outcome: Outcome
    reward: float
    confidence: float
    steps: list[dict[str, Any]] = field(default_factory=list)
    criteria_met: int = 0
    criteria_total: int = 0
    lessons: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=utcnow)
    tokens: dict[str, int] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    context: dict[str, Any] = field(default_factory=dict)
    intent: str = "generic"
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "goal": self.goal,
            "intent": self.intent,
            "outcome": self.outcome.value,
            "reward": round(self.reward, 3),
            "confidence": round(self.confidence, 3),
            "steps": [dict(s) for s in self.steps],
            "criteria_met": self.criteria_met,
            "criteria_total": self.criteria_total,
            "lessons": list(self.lessons),
            "created_at": self.created_at,
            "tokens": dict(self.tokens),
            "tags": list(self.tags),
            "context": _jsonable(self.context),
            "duration_ms": round(self.duration_ms, 2),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Episode":
        return cls(
            id=str(data["id"]),
            goal=str(data.get("goal", "")),
            outcome=Outcome(str(data.get("outcome", "failure"))),
            reward=float(data.get("reward", 0.0)),
            confidence=float(data.get("confidence", 0.0)),
            steps=[dict(s) for s in (data.get("steps") or [])],
            criteria_met=int(data.get("criteria_met", 0)),
            criteria_total=int(data.get("criteria_total", 0)),
            lessons=list(data.get("lessons") or []),
            created_at=str(data.get("created_at", utcnow())),
            tokens={str(k): int(v) for k, v in (data.get("tokens") or {}).items()},
            tags=list(data.get("tags") or []),
            context=dict(data.get("context") or {}),
            intent=str(data.get("intent", "generic")),
            duration_ms=float(data.get("duration_ms", 0.0)),
        )


def _jsonable(value: Any) -> Any:
    """Best-effort conversion so action outputs never break serialisation."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return str(value)
