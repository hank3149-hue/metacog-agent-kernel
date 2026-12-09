"""The metacognitive loop itself.

    Observe -> Hypothesize (multi-branch) -> Gate -> Act -> Verify & Reflect -> Consolidate

Each stage leaves evidence in the trace. The loop is deliberately explicit: a
plan is a hypothesis, an action is a gated experiment, verification is measured
against pre-declared criteria, and the only thing that survives the run is a
small set of lessons with a weight.
"""

from __future__ import annotations

import time
import uuid
import math
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

from .evolution import derive_candidate_from_run
from .guardrail import Budget, Decision, Guardrail, GuardrailPolicy, token_estimate
from .ledger import (
    ACCEPTANCE_CLASSES,
    AcceptanceClass,
    EvidenceLedger,
    canonical_json,
    sha256_hex,
)
from .llm_planner import LLMPlanner
from .memory import MemoryStore, derive_lessons
from .models import ActionRecord, Critique, Episode, Lesson, Outcome, Step
from .planner import (
    DAGPlan,
    HeuristicCritic,
    HeuristicPlanner,
    Observation,
    PlanError,
    classify_intent,
    resolve_placeholders,
)
from .tools import (
    SideEffect,
    Sandbox,
    ToolContext,
    ToolError,
    ToolRegistry,
    ToolTimeout,
    default_registry,
)
from .trace import RunTrace

__all__ = ["KernelConfig", "KernelResult", "MetacogKernel"]

# Effects that cannot be assumed absent when the call's completion is unknown.
_EFFECTFUL = frozenset({SideEffect.WRITE, SideEffect.DESTRUCTIVE, SideEffect.EXTERNAL})

StageListener = Callable[[str, str, dict[str, Any]], None]


@dataclass
class KernelConfig:
    """Tunables for one kernel instance."""

    max_attempts: int = 2
    memory_k_episodes: int = 4
    memory_k_lessons: int = 6
    min_lesson_score: float = 0.02
    rollback_on_failure: bool = False
    trace_dir: str | None = None
    agent_id: str = "metacog"
    ledger_path: str | None = None
    acceptance_class: str = AcceptanceClass.MACHINE_VERIFIABLE
    auto_propose_evolution: bool = False

    def __post_init__(self) -> None:
        for key in ("max_attempts", "memory_k_episodes", "memory_k_lessons"):
            value = getattr(self, key)
            if type(value) is not int or value < (1 if key == "max_attempts" else 0):
                raise ValueError(f"invalid kernel limit: {key}")
        if (isinstance(self.min_lesson_score, bool) or not isinstance(self.min_lesson_score, (int, float))
                or not math.isfinite(self.min_lesson_score) or not 0 <= self.min_lesson_score <= 1):
            raise ValueError("invalid lesson score")
        if type(self.rollback_on_failure) is not bool:
            raise ValueError("rollback_on_failure must be boolean")
        if self.trace_dir is not None and not isinstance(self.trace_dir, str):
            raise ValueError("trace_dir must be text or None")
        if not isinstance(self.agent_id, str) or not self.agent_id.strip():
            raise ValueError("agent_id must be nonempty")
        if self.ledger_path is not None and not isinstance(self.ledger_path, str):
            raise ValueError("ledger_path must be text or None")
        if self.acceptance_class not in ACCEPTANCE_CLASSES:
            raise ValueError(f"invalid acceptance_class: {self.acceptance_class!r}")
        if type(self.auto_propose_evolution) is not bool:
            raise ValueError("auto_propose_evolution must be boolean")

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_attempts": self.max_attempts,
            "memory_k_episodes": self.memory_k_episodes,
            "memory_k_lessons": self.memory_k_lessons,
            "min_lesson_score": self.min_lesson_score,
            "rollback_on_failure": self.rollback_on_failure,
            "trace_dir": self.trace_dir,
            "agent_id": self.agent_id,
            "ledger_path": self.ledger_path,
            "acceptance_class": self.acceptance_class,
            "auto_propose_evolution": self.auto_propose_evolution,
        }


@dataclass
class KernelResult:
    """The complete record of one run, ready for JSON, CLI output or a report."""

    run_id: str
    goal: str
    intent: str
    outcome: Outcome
    reward: float
    confidence: float
    attempts: int
    plan: DAGPlan | None
    alternatives: list[dict[str, Any]]
    actions: list[ActionRecord]
    critique: Critique
    lessons: list[Lesson]
    episode: Episode
    stopped_reason: str | None
    budget: Budget
    duration_ms: float
    hypothesis_rounds: list[dict[str, Any]] = field(default_factory=list)
    trace_jsonl: str | None = None
    trace_markdown: str | None = None
    derived_state: dict[str, Any] | None = None
    evolution_candidate: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.outcome is Outcome.SUCCESS

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "goal": self.goal,
            "intent": self.intent,
            "outcome": self.outcome.value,
            "reward": round(self.reward, 3),
            "confidence": round(self.confidence, 3),
            "attempts": self.attempts,
            "plan": self.plan.to_dict() if self.plan else None,
            "alternatives": [dict(item) for item in self.alternatives],
            "hypothesis_rounds": [dict(item) for item in self.hypothesis_rounds],
            "actions": [action.to_dict() for action in self.actions],
            "critique": self.critique.to_dict(),
            "lessons": [lesson.to_dict() for lesson in self.lessons],
            "episode_id": self.episode.id,
            "stopped_reason": self.stopped_reason,
            "budget": self.budget.to_dict(),
            "duration_ms": round(self.duration_ms, 2),
            "trace_jsonl": self.trace_jsonl,
            "trace_markdown": self.trace_markdown,
            "derived_state": self.derived_state,
            "evolution_candidate": self.evolution_candidate,
        }

    def summary(self) -> str:
        lines = [
            f"run      {self.run_id}",
            f"goal     {self.goal}",
            f"outcome  {self.outcome.value.upper()}  (reward {self.reward:.2f}, confidence {self.confidence:.2f})",
            f"attempts {self.attempts}   steps {len(self.actions)}   tokens {self.budget.tokens}   "
            f"{self.duration_ms:.0f} ms",
        ]
        if self.plan:
            lines.append(f"plan     {self.plan.name}: {len(self.plan.nodes)} nodes, depth {self.plan.depth()}")
        if self.stopped_reason:
            lines.append(f"stopped  {self.stopped_reason}")
        for action in self.actions:
            mark = "ok  " if action.ok else ("deny" if action.denied else "fail")
            detail = action.error or _preview(action.output)
            lines.append(f"  [{mark}] {action.step.tool:<10} {detail}")
        lines.append(f"critic   {'passed' if self.critique.ok else 'failed'} ({self.critique.score:.2f})")
        if self.critique.reflection:
            lines.append(f"reflect  {self.critique.reflection}")
        if self.lessons:
            lines.append("lessons  " + ", ".join(lesson.key for lesson in self.lessons))
        return "\n".join(lines)


def _preview(value: Any) -> str:
    text = str(value)
    return text if len(text) <= 100 else text[:97] + "..."


class MetacogKernel:
    """Runs the five-stage loop against a sandbox, memory and a tool registry."""

    def __init__(
        self,
        *,
        sandbox: Sandbox,
        tools: ToolRegistry | None = None,
        memory: MemoryStore | None = None,
        guardrail: Guardrail | None = None,
        planner: Any | None = None,
        critic: Any | None = None,
        config: KernelConfig | None = None,
        listener: StageListener | None = None,
        ledger: EvidenceLedger | None = None,
    ) -> None:
        self.sandbox = sandbox
        self.tools = tools or default_registry()
        self.memory = memory or MemoryStore(":memory:")
        self.config = config or KernelConfig()
        self.ledger = ledger or (EvidenceLedger(self.config.ledger_path) if self.config.ledger_path else None)
        if guardrail is None:
            self.guardrail = Guardrail(GuardrailPolicy(), sandbox=sandbox)
        else:
            self.guardrail = guardrail
            if self.guardrail.assessor.sandbox is None:
                self.guardrail.assessor.sandbox = sandbox
        policy = self.guardrail.policy
        self.planner = planner or HeuristicPlanner()
        self.critic = critic or HeuristicCritic()
        self.listener = listener
        self.budget = Budget(
            max_steps=policy.max_steps,
            max_tool_calls=policy.max_tool_calls,
            max_seconds=policy.max_seconds,
            max_tokens=policy.max_tokens,
        )
        self.trace = RunTrace(run_id="init", goal="")
        self._pending_undo: list[tuple[Any, dict[str, Any], Any, ToolContext, ActionRecord]] = []
        self._alternatives: list[dict[str, Any]] = []
        self._hypothesis_rounds: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ #
    # stages
    # ------------------------------------------------------------------ #
    def observe(self, goal: str, context: dict[str, Any] | None = None) -> Observation:
        intent = classify_intent(goal)
        # Episodes with no lexical overlap are not evidence about this goal; the
        # recall blend would otherwise give them ~0.4 from recency and reward.
        episodes = self.memory.recall_episodes(
            goal, k=self.config.memory_k_episodes, require_overlap=True
        )
        lessons = self.memory.recall_lessons(
            goal, k=self.config.memory_k_lessons, min_score=self.config.min_lesson_score
        )
        novelty = 1.0 - (episodes[0][1] if episodes else 0.0)
        observation = Observation(
            goal=goal,
            intent=intent,
            context=dict(context or {}),
            episodes=episodes,
            lessons=lessons,
            tools=self.tools.names(),
            workspace_files=self.sandbox.files(limit=50),
            novelty=round(novelty, 3),
        )
        self._emit("observe", "observation", observation=observation.to_dict())
        return observation

    def _calibrate(self, base: float, observation: Observation) -> float:
        """Blend a prior with the empirical reward of similar past episodes."""
        if not observation.episodes:
            return round(min(0.99, max(0.05, base)), 3)
        total = sum(score for _, score in observation.episodes) or 1.0
        empirical = sum(episode.reward * score for episode, score in observation.episodes) / total
        support = min(1.0, total)
        blended = base * (1 - 0.5 * support) + empirical * 0.5 * support
        return round(min(0.99, max(0.05, blended)), 3)

    def expected_value(self, plan: DAGPlan) -> float:
        """EV = p - (1-p)·0.5·risk - 0.03·nodes + 0.02·lessons_used."""
        probability = plan.confidence
        risk_cost = (1 - probability) * 0.5 * plan.risk
        step_cost = 0.03 * len(plan.nodes)
        memory_bonus = 0.02 * len(plan.used_lessons)
        return round(probability - risk_cost - step_cost + memory_bonus, 4)

    def hypothesize(self, observation: Observation) -> DAGPlan:
        """Score every candidate branch and keep the highest expected value."""
        candidates = self.planner.propose(observation)
        scored: list[dict[str, Any]] = []
        for plan in candidates:
            if plan.prior_confidence is None:
                plan.prior_confidence = plan.confidence
            plan.confidence = self._calibrate(plan.confidence, observation)
            scored.append(
                {
                    "name": plan.name,
                    "confidence": round(plan.confidence, 3),
                    "expected_value": self.expected_value(plan),
                    "risk": round(plan.risk, 3),
                    "nodes": len(plan.nodes),
                    "used_lessons": list(plan.used_lessons),
                    "plan": plan,
                }
            )
        scored.sort(key=lambda item: item["expected_value"], reverse=True)
        chosen = scored[0]
        for item in scored:
            item["chosen"] = item is chosen
        self._alternatives = [
            {key: value for key, value in item.items() if key != "plan"} for item in scored
        ]
        self._hypothesis_rounds.append(
            {"round": len(self._hypothesis_rounds) + 1, "phase": "initial", "alternatives": list(self._alternatives)}
        )
        self._emit(
            "hypothesize",
            "branches_scored",
            alternatives=[
                {key: value for key, value in item.items() if key != "plan"} for item in scored
            ],
        )
        return chosen["plan"]

    def execute(
        self, plan: DAGPlan, observation: Observation
    ) -> tuple[list[ActionRecord], dict[str, Any], str | None]:
        """Walk the DAG in dependency order, gating every single call."""
        actions: list[ActionRecord] = []
        context: dict[str, Any] = {}
        failed_nodes: set[str] = set()
        stop_reason: str | None = None
        try:
            order = plan.order()
        except PlanError as exc:
            self._emit("act", "invalid_plan", error=str(exc))
            return actions, context, f"invalid plan: {exc}"

        for node in order:
            if any(dependency in failed_nodes for dependency in node.depends_on):
                node.status = "skipped"
                failed_nodes.add(node.id)
                self._emit("act", "node_skipped", node=node.id, reason="dependency failed")
                continue

            limit = self.budget.stop_reason()
            if limit:
                stop_reason = limit
                self._emit("act", "budget_stop", reason=limit)
                break

            if node.tool not in self.tools:
                error = f"Unknown tool: {node.tool}"
                node.status = "failed"
                failed_nodes.add(node.id)
                actions.append(
                    ActionRecord(step=Step(node.tool, node.args, node.rationale, node.origin), ok=False, node_id=node.id, error=error)
                )
                self._emit("act", "node_failed", node=node.id, error=error)
                continue

            try:
                args = resolve_placeholders(node.args, context)
            except PlanError as exc:
                node.status = "failed"
                failed_nodes.add(node.id)
                actions.append(
                    ActionRecord(step=Step(node.tool, node.args, node.rationale, node.origin), ok=False, node_id=node.id, error=str(exc))
                )
                self._emit("act", "binding_failed", node=node.id, error=str(exc))
                continue

            spec = self.tools.get(node.tool)
            decision = self.guardrail.gate(
                spec,
                args,
                # Memory calibration may rank plans but never widen authority.
                confidence=plan.authority_confidence(),
                budget=self.budget,
                goal=observation.goal,
            )
            # Reserve this step AFTER the budget gate, as in the async runner.
            # Charging before the gate incorrectly denies the final permitted step.
            self.budget.steps += 1
            self._emit(
                "gate",
                "gate",
                node=node.id,
                tool=node.tool,
                decision=decision.to_dict(),
            )

            if decision.decision is Decision.DENY:
                node.status = "denied"
                failed_nodes.add(node.id)
                actions.append(
                    ActionRecord(
                        step=Step(node.tool, args, node.rationale, node.origin),
                        ok=False,
                        node_id=node.id,
                        error="; ".join(decision.reasons[-1:]),
                        denied=True,
                        risk=decision.risk.value,
                    )
                )
                stop_reason = f"guardrail denied `{node.tool}`: {decision.reasons[-1]}"
                self._emit("gate", "denied", node=node.id, tool=node.tool, reasons=decision.reasons)
                break

            if decision.decision is Decision.ASK:
                request = self.guardrail.request_approval(spec, args, decision, goal=observation.goal)
                # Only a literal boolean True is valid human authorization.
                # E.g. "False" and 1 must never be interpreted as approval.
                # Approvers can be remote/optional services; an outage or
                # malformed implementation must fail closed, not strand earlier
                # completed effects outside the rollback/accounting path.
                try:
                    approved = self.guardrail.approver(request) is True
                except Exception as exc:
                    approved = False
                    self._emit("gate", "approval_error", node=node.id,
                               tool=node.tool, exception_type=type(exc).__name__)
                self._emit(
                    "gate",
                    "approval",
                    node=node.id,
                    tool=node.tool,
                    approved=approved,
                    request=request.to_dict(),
                )
                if not approved:
                    node.status = "denied"
                    failed_nodes.add(node.id)
                    actions.append(
                        ActionRecord(
                            step=Step(node.tool, args, node.rationale, node.origin),
                            ok=False,
                            node_id=node.id,
                            error="approval refused",
                            denied=True,
                            risk=decision.risk.value,
                        )
                    )
                    stop_reason = f"approval required for `{node.tool}`"
                    break

            tool_context = ToolContext(sandbox=self.sandbox, dry_run=self.guardrail.policy.dry_run)
            started = time.perf_counter()
            step = Step(node.tool, args, node.rationale, node.origin)
            effectful = spec.side_effect in _EFFECTFUL and not tool_context.dry_run
            failure: str | None = None
            unknown_effect = False
            try:
                self.budget.tool_calls += 1
                output = self.tools.invoke(node.tool, args, tool_context)
            except ToolTimeout as exc:
                failure = str(exc)
                unknown_effect = effectful and exc.still_running
            except ToolError as exc:
                failure = str(exc)
            except Exception as exc:  # noqa: BLE001 - a tool bug must not abort accounting
                # Do not echo arbitrary exception text (it may carry data); the
                # type is enough to diagnose. Effects of a crashed effectful
                # tool are unknown: it may have failed after mutating state.
                failure = f"unexpected {type(exc).__name__} raised by tool"
                unknown_effect = effectful
            duration = (time.perf_counter() - started) * 1000
            if failure is None:
                node.status = "done"
                context[node.id] = output
                self.budget.spend_tokens(token_estimate(args, output))
                record = ActionRecord(
                    step=step,
                    ok=True,
                    node_id=node.id,
                    output=output,
                    risk=decision.risk.value,
                    duration_ms=duration,
                )
                actions.append(record)
                if spec.rollback is not None:
                    self._pending_undo.append((spec, args, output, tool_context, record))
                self._emit(
                    "act",
                    "node_done",
                    node=node.id,
                    tool=node.tool,
                    risk=decision.risk.value,
                    duration_ms=round(duration, 2),
                )
            else:
                node.status = "failed"
                failed_nodes.add(node.id)
                actions.append(
                    ActionRecord(
                        step=step,
                        ok=False,
                        node_id=node.id,
                        error=failure,
                        risk=decision.risk.value,
                        duration_ms=duration,
                        side_effects_unknown=unknown_effect,
                    )
                )
                self._emit("act", "node_failed", node=node.id, tool=node.tool, error=failure,
                           side_effects_unknown=unknown_effect)
                if unknown_effect:
                    # Re-planning or retrying now could duplicate a write that is
                    # still in flight. Halt; an operator must reconcile state.
                    stop_reason = (
                        f"`{node.tool}` did not complete cleanly and its side effects are unknown; "
                        "halted to avoid duplicate or conflicting effects"
                    )
                    self._emit("act", "unknown_effect_stop", node=node.id, tool=node.tool)
                    break

            failures = [record for record in actions if not record.ok and not record.denied]
            if len(failures) >= self.guardrail.policy.max_consecutive_failures:
                stop_reason = f"stopped after {len(failures)} failed actions"
                self._emit("act", "failure_stop", reason=stop_reason, failed=len(failures))
                break

        return actions, context, stop_reason

    def verify(
        self, plan: DAGPlan, actions: Sequence[ActionRecord], attempt: int
    ) -> Critique:
        critique = self.critic.verify(
            plan, actions, self.sandbox, dry_run=self.guardrail.policy.dry_run
        )
        risks = [record.risk for record in actions if record.ok]
        reflection = (
            f"Attempt {attempt}/{self.config.max_attempts}: {critique.score:.0%} of the success "
            f"criteria met across {len(actions)} action(s). "
            f"Budget used: {self.budget.steps} steps, {self.budget.tool_calls} tool calls, "
            f"~{self.budget.tokens} tokens, {self.budget.elapsed:.2f}s. "
        )
        if critique.ok:
            reflection += "Criteria are satisfied; the plan is retained."
        elif critique.suggestion:
            reflection += f"Correction: {critique.suggestion}."
        critique.reflection = reflection
        self.trace.data["critique"] = critique.to_dict()
        self._emit("verify", "critique", critique=critique.to_dict(), risks=risks)
        return critique

    def consolidate(
        self,
        observation: Observation,
        plan: DAGPlan,
        actions: Sequence[ActionRecord],
        critique: Critique,
        outcome: Outcome,
        confidence: float,
        duration_ms: float,
        stopped_reason: str | None,
    ) -> tuple[Episode, list[Lesson]]:
        success = outcome is Outcome.SUCCESS
        lessons = derive_lessons(observation.goal, observation.intent, actions, critique, success=success)
        stored: list[Lesson] = [self.memory.upsert_lesson(lesson) for lesson in lessons]
        reinforced: list[dict[str, Any]] = []
        for key in plan.used_lessons:
            updated = self.memory.reinforce(key, success)
            if updated is not None:
                reinforced.append({"key": key, "weight": updated.weight, "success": success})

        criteria_met = len(plan.success_criteria) - len(critique.failed_criteria)
        episode = Episode(
            id=self.trace.run_id,
            goal=observation.goal,
            outcome=outcome,
            reward=outcome.reward,
            confidence=confidence,
            steps=[record.to_dict() for record in actions],
            criteria_met=max(0, criteria_met),
            criteria_total=len(plan.success_criteria),
            lessons=[lesson.key for lesson in stored],
            tags=[observation.intent, outcome.value] + (["stopped"] if stopped_reason else []),
            context=observation.context,
            intent=observation.intent,
            duration_ms=duration_ms,
        )
        self.memory.add_episode(episode)
        self._emit(
            "consolidate",
            "memory_written",
            episode=episode.id,
            lessons=[lesson.to_dict() for lesson in stored],
            reinforced=reinforced,
        )
        self.trace.data["lessons"] = [lesson.to_dict() for lesson in stored]
        return episode, stored

    # ------------------------------------------------------------------ #
    # rollback
    # ------------------------------------------------------------------ #
    def rollback(self) -> list[str]:
        """Undo every restorable action, newest first."""
        undone: list[str] = []
        for spec, args, output, context, record in reversed(self._pending_undo):
            if spec.rollback is None:
                continue
            try:
                spec.rollback(context, args, output)
            except Exception as exc:  # noqa: BLE001 - rollback must never mask the run
                reason = str(exc) if isinstance(exc, ToolError) else f"unexpected {type(exc).__name__}"
                # Mark the exact record: a failed rollback must never be
                # reported as rolled back because a sibling call succeeded.
                record.rollback_error = reason
                self._emit("act", "rollback_failed", tool=spec.name, node=record.node_id, error=reason)
            else:
                record.rolled_back = True
                undone.append(f"{spec.name}({args.get('path', '')})")
                self._emit("act", "rollback", tool=spec.name, node=record.node_id, args=args)
        self._pending_undo = []
        return undone

    # ------------------------------------------------------------------ #
    # the loop
    # ------------------------------------------------------------------ #
    def run(
        self,
        goal: str,
        context: dict[str, Any] | None = None,
        *,
        tags: list[str] | None = None,
        operation_key: str | None = None,
        target_paths: Sequence[str] | None = None,
    ) -> KernelResult:
        started = time.perf_counter()
        run_id = f"run-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        input_snap = (
            EvidenceLedger.snapshot_paths(self.sandbox.root, target_paths)
            if (self.ledger is not None and target_paths)
            else None
        )
        replayed_from_ledger = False
        if self.ledger is not None:
            op_key = operation_key or run_id
            req_digest = sha256_hex(
                canonical_json({"goal": goal, "context": dict(context or {}), "snapshot": input_snap})
            )
            start_ev = self.ledger.record_run_start(
                run_id=run_id,
                subject=goal,
                operation_key=op_key,
                request_digest=req_digest,
                input_snapshot=input_snap,
                acceptance_class=self.config.acceptance_class,
            )
            replayed_from_ledger = start_ev.payload.get("run_id") != run_id
        self.trace = RunTrace(run_id=run_id, goal=goal)
        self.budget = Budget(
            max_steps=self.guardrail.policy.max_steps,
            max_tool_calls=self.guardrail.policy.max_tool_calls,
            max_seconds=self.guardrail.policy.max_seconds,
            max_tokens=self.guardrail.policy.max_tokens,
        )
        self._pending_undo = []
        self._hypothesis_rounds = []
        self.trace.data["goal"] = goal
        self.trace.data["tags"] = list(tags or [])
        self._emit("observe", "run_started", config=self.config.to_dict())

        if isinstance(self.planner, LLMPlanner):
            self.planner.start_run(budget=self.budget, trace=self._emit, registry=self.tools)
        observation = self.observe(goal, context)
        plan = self.hypothesize(observation)
        self.trace.data["plan"] = plan.to_dict()
        self.trace.data["hypotheses"] = list(self._alternatives)
        self.trace.data["hypothesis_rounds"] = [dict(round_item) for round_item in self._hypothesis_rounds]

        all_actions: list[ActionRecord] = []
        attempts = 0
        stop_reason: str | None = None
        critique = Critique(ok=False, score=0.0, reasons=["plan was never attempted"])

        for attempt in range(1, self.config.max_attempts + 1):
            attempts = attempt
            self._emit("plan", "attempt_started", attempt=attempt, plan=plan.name)
            actions, _context, stop = self.execute(plan, observation)
            all_actions.extend(actions)
            try:
                critique = self.verify(plan, actions, attempt)
            except Exception as exc:  # critical: never strand completed effects after a critic crash
                kind = type(exc).__name__
                critique = Critique(ok=False, score=0.0, reasons=[f"critic exception: {kind}"])
                stop_reason = f"critic exception: {kind}"
                self._emit("verify", "critic_failed", exception_type=kind)
                break
            # An injected critic is not allowed to certify failed executions or
            # return malformed success values. Do not echo its arbitrary text.
            if (not isinstance(critique, Critique)
                    or type(critique.ok) is not bool
                    or isinstance(critique.score, bool)
                    or not isinstance(critique.score, (int, float))
                    or not math.isfinite(critique.score)
                    or not 0 <= critique.score <= 1
                    or (critique.ok and (critique.score <= 0 or not plan.success_criteria
                                         or any(not action.ok for action in actions)))):
                critique = Critique(ok=False, score=0.0, reasons=["critic contract or evidence violated"])
                stop_reason = "critic failed validation"
                self._emit("verify", "critic_rejected", reason="invalid verdict or incomplete evidence")
                break
            if stop:
                stop_reason = stop
                break
            if critique.ok:
                break
            if attempt < self.config.max_attempts:
                try:
                    candidates = self.planner.replan(observation, plan, critique, actions)
                    if candidates:
                        plan = self._select(candidates, observation)
                        self._emit(
                            "plan", "replanned", attempt=attempt, new_plan=plan.to_dict(),
                            reason=critique.reasons[:3],
                        )
                except Exception as exc:  # covers third-party planner and malformed candidate
                    kind = type(exc).__name__
                    stop_reason = f"replan exception: {kind}"
                    self._emit("plan", "replan_failed", exception_type=kind)
                    break
            self.trace.data["plan"] = plan.to_dict()

        duration_ms = (time.perf_counter() - started) * 1000
        if stop_reason:
            outcome = Outcome.PARTIAL
        elif critique.ok:
            outcome = Outcome.SUCCESS
        elif critique.score > 0:
            outcome = Outcome.PARTIAL
        else:
            outcome = Outcome.FAILURE

        if outcome is not Outcome.SUCCESS and self.config.rollback_on_failure:
            undone = self.rollback()
            if undone:
                self._emit("verify", "rolled_back", tools=undone)

        episode, lessons = self.consolidate(
            observation,
            plan,
            all_actions,
            critique,
            outcome,
            plan.confidence,
            duration_ms,
            stop_reason,
        )

        self.trace.data.update(
            {
                "outcome": outcome.value,
                "reward": outcome.reward,
                "confidence": plan.confidence,
                "attempts": attempts,
                "actions": [action.to_dict() for action in all_actions],
                "critique": critique.to_dict(),
                "budget": self.budget.to_dict(),
                "stopped_reason": stop_reason,
                "plan": plan.to_dict(),
                "hypothesis_rounds": [dict(round_item) for round_item in self._hypothesis_rounds],
            }
        )
        self._emit(
            "consolidate",
            "run_finished",
            outcome=outcome.value,
            attempts=attempts,
            duration_ms=round(duration_ms, 2),
        )

        trace_jsonl: str | None = None
        trace_markdown: str | None = None
        if self.config.trace_dir:
            directory = Path(self.config.trace_dir)
            trace_jsonl = str(self.trace.write_jsonl(directory / f"{run_id}.jsonl"))
            trace_markdown = str(self.trace.write_markdown(directory / f"{run_id}.md"))

        result = KernelResult(
            run_id=run_id,
            goal=goal,
            intent=observation.intent,
            outcome=outcome,
            reward=outcome.reward,
            confidence=plan.confidence,
            attempts=attempts,
            plan=plan,
            alternatives=list(self._alternatives),
            actions=all_actions,
            critique=critique,
            lessons=lessons,
            episode=episode,
            stopped_reason=stop_reason,
            budget=self.budget,
            duration_ms=duration_ms,
            hypothesis_rounds=[dict(round_item) for round_item in self._hypothesis_rounds],
            trace_jsonl=trace_jsonl,
            trace_markdown=trace_markdown,
        )
        if self.ledger is not None:
            effect_unknown = any(
                a.error is not None
                and ("timeout" in a.error.lower() or "effect_unknown" in a.error.lower())
                for a in all_actions
            )
            action_summary = [
                {"tool": a.step.tool, "node_id": a.node_id, "ok": a.ok, "denied": a.denied}
                for a in all_actions
            ]
            if not replayed_from_ledger:
                self.ledger.record_run_finish(
                    run_id=run_id,
                    subject=goal,
                    outcome=outcome.value,
                    passed=outcome is Outcome.SUCCESS,
                    effect_unknown=effect_unknown,
                    confidence=plan.confidence,
                    stopped_reason=stop_reason,
                    input_snapshot=input_snap,
                    action_summary=action_summary,
                )
                if self.config.auto_propose_evolution:
                    cand = derive_candidate_from_run(result)
                    if cand is not None:
                        self.ledger.record_candidate(cand.to_dict(), operation_key=f"cand-{run_id}")
                        result.evolution_candidate = cand.to_dict()
            result.derived_state = self.ledger.derive_state(
                goal,
                acceptance_class=self.config.acceptance_class,
                current_snapshot=input_snap,
            )
        return result

    def _select(self, candidates: Sequence[DAGPlan], observation: Observation) -> DAGPlan:
        scored: list[dict[str, Any]] = []
        for plan in candidates:
            if plan.prior_confidence is None:
                plan.prior_confidence = plan.confidence
            plan.confidence = self._calibrate(plan.confidence, observation)
            scored.append(
                {
                    "name": plan.name,
                    "confidence": round(plan.confidence, 3),
                    "expected_value": self.expected_value(plan),
                    "risk": round(plan.risk, 3),
                    "nodes": len(plan.nodes),
                    "used_lessons": list(plan.used_lessons),
                    "plan": plan,
                }
            )
        scored.sort(key=lambda item: item["expected_value"], reverse=True)
        chosen = scored[0]
        for item in scored:
            item["chosen"] = item is chosen
        self._alternatives = [
            {key: value for key, value in item.items() if key != "plan"} for item in scored
        ]
        self.trace.data["hypotheses"] = list(self._alternatives)
        self._hypothesis_rounds.append(
            {"round": len(self._hypothesis_rounds) + 1, "phase": "replan", "alternatives": list(self._alternatives)}
        )
        self.trace.data["hypothesis_rounds"] = [dict(round_item) for round_item in self._hypothesis_rounds]
        self._emit(
            "hypothesize",
            "branches_scored",
            alternatives=[dict(item) for item in self._alternatives],
        )
        return chosen["plan"]

    # ------------------------------------------------------------------ #
    def _emit(self, stage: str, event: str, **payload: Any) -> None:
        self.trace.emit(stage, event, **payload)
        if self.listener is not None:
            try:
                self.listener(stage, event, payload)
            except Exception:  # noqa: BLE001 - a broken listener must not break a run
                pass


def replay(result_or_episode: Episode, kernel: "MetacogKernel") -> KernelResult:
    """Re-run a stored episode's goal against current memory (used by ``replay``)."""
    return kernel.run(result_or_episode.goal, dict(result_or_episode.context), tags=["replay"])
