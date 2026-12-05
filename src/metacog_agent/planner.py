"""Hierarchical goal decomposition into a dependency DAG, plus a reference planner.

A plan has three levels:

1. **Goal** — the sentence the user gave.
2. **Sub-tasks** — named chunks of work ("locate", "read", "analyse", "report").
3. **Nodes** — individual tool calls, each with explicit ``depends_on`` edges.

Execution order is a topological sort of the nodes, so independent work can be
reordered or skipped without breaking the plan. ``{{{node.field}}}`` placeholders
carry data between nodes, which is what makes a recovered plan possible: the
reader can consume whatever the locator found instead of a path guessed up front.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .models import ActionRecord, Critique, Episode, Lesson, Risk
from .tools import Sandbox

__all__ = [
    "DAGPlan",
    "HeuristicCritic",
    "HeuristicPlanner",
    "Observation",
    "PlanError",
    "SubTask",
    "TaskNode",
    "classify_intent",
    "extract_paths",
    "resolve_placeholders",
]

_PLACEHOLDER = re.compile(r"\{\{([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*)\}\}")
_PATH_RE = re.compile(r"[0-9A-Za-z_./-]+\.(?:csv|tsv|txt|md|json|jsonl|log|ya?ml|py|ini|cfg)")

_INTENT_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("cleanup", ("delete", "remove", "clean", "wipe", "erase", "삭제")),
    ("summarize", ("summarize", "summarise", "summary", "digest", "abstract", "요약")),
    (
        "compute",
        ("average", "mean", "median", "calculate", "compute", "sum", "total", "statistics", "평균", "계산"),
    ),
    ("inspect", ("inspect", "list", "find", "search", "audit", "survey", "check", "조사", "확인")),
    ("write", ("write", "draft", "create", "save", "작성")),
]


def classify_intent(goal: str) -> str:
    """Keyword intent classification with word-boundary care ("sum" != "summary")."""
    words = re.findall(r"[0-9a-zA-Z가-힣]+", (goal or "").lower())
    for intent, keywords in _INTENT_KEYWORDS:
        for keyword in keywords:
            for word in words:
                if word == keyword:
                    return intent
                if len(keyword) >= 5 and word.startswith(keyword):
                    return intent
    return "generic"


def extract_paths(text: str) -> list[str]:
    """Pull likely file paths out of a goal sentence, in order of appearance."""
    seen: list[str] = []
    for match in _PATH_RE.finditer(text or ""):
        candidate = match.group(0)
        if candidate not in seen:
            seen.append(candidate)
    return seen


class PlanError(Exception):
    """A plan is malformed (cycle, unknown dependency, unresolved binding)."""


@dataclass
class TaskNode:
    """One tool call inside the plan DAG."""

    id: str
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    depends_on: list[str] = field(default_factory=list)
    rationale: str = ""
    origin: str = "plan"
    status: str = "pending"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "tool": self.tool,
            "args": _jsonable(self.args),
            "depends_on": list(self.depends_on),
            "rationale": self.rationale,
            "origin": self.origin,
            "status": self.status,
        }


@dataclass
class SubTask:
    """Level-2 grouping of nodes; purely structural, used for reporting."""

    id: str
    description: str
    node_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "description": self.description, "nodes": list(self.node_ids)}


@dataclass
class DAGPlan:
    """A candidate hypothesis: decomposition plus measurable success criteria."""

    goal: str
    name: str
    hypothesis: str
    subtasks: list[SubTask] = field(default_factory=list)
    nodes: list[TaskNode] = field(default_factory=list)
    success_criteria: list[dict[str, Any]] = field(default_factory=list)
    confidence: float = 0.5
    risk: float = 0.0
    used_lessons: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # Confidence as proposed by the planner, before memory calibration. Memory
    # may rank candidates, but it must never *raise* the confidence that the
    # guardrail uses to decide ALLOW versus ASK (see authority_confidence).
    prior_confidence: float | None = None

    def authority_confidence(self) -> float:
        """Confidence the guardrail may act on: memory can only lower it."""
        if self.prior_confidence is None:
            return self.confidence
        return min(self.prior_confidence, self.confidence)

    def node(self, node_id: str) -> TaskNode:
        for node in self.nodes:
            if node.id == node_id:
                return node
        raise PlanError(f"Unknown node id: {node_id}")

    def order(self) -> list[TaskNode]:
        """Kahn topological sort; raises PlanError on cycles or dangling edges."""
        by_id = {node.id: node for node in self.nodes}
        if len(by_id) != len(self.nodes):
            raise PlanError("Duplicate node ids in plan")
        indegree = {node.id: 0 for node in self.nodes}
        children: dict[str, list[str]] = {node.id: [] for node in self.nodes}
        for node in self.nodes:
            for dependency in node.depends_on:
                if dependency not in by_id:
                    raise PlanError(f"Node '{node.id}' depends on unknown node '{dependency}'")
                indegree[node.id] += 1
                children[dependency].append(node.id)
        ready = [node.id for node in self.nodes if indegree[node.id] == 0]
        ordered: list[TaskNode] = []
        while ready:
            current = ready.pop(0)
            ordered.append(by_id[current])
            for child in children[current]:
                indegree[child] -= 1
                if indegree[child] == 0:
                    ready.append(child)
        if len(ordered) != len(self.nodes):
            raise PlanError("Plan contains a dependency cycle")
        return ordered

    def depth(self) -> int:
        """Longest dependency chain, i.e. the critical path length."""
        memo: dict[str, int] = {}

        def walk(node_id: str) -> int:
            if node_id in memo:
                return memo[node_id]
            node = self.node(node_id)
            memo[node_id] = 1 + max((walk(dep) for dep in node.depends_on), default=0)
            return memo[node_id]

        return max((walk(node.id) for node in self.nodes), default=0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "name": self.name,
            "hypothesis": self.hypothesis,
            "subtasks": [subtask.to_dict() for subtask in self.subtasks],
            "nodes": [node.to_dict() for node in self.nodes],
            "success_criteria": _jsonable(self.success_criteria),
            "confidence": round(self.confidence, 3),
            "authority_confidence": round(self.authority_confidence(), 3),
            "risk": round(self.risk, 3),
            "used_lessons": list(self.used_lessons),
            "notes": list(self.notes),
            "depth": self.depth() if self.nodes else 0,
        }


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


# --------------------------------------------------------------------------- #
# placeholder resolution
# --------------------------------------------------------------------------- #
def _navigate(output: Any, path: Sequence[str], binding: str) -> Any:
    current = output
    for token in path:
        if isinstance(current, dict):
            if token not in current:
                raise PlanError(f"Binding '{binding}' has no key '{token}'")
            current = current[token]
        elif isinstance(current, (list, tuple)):
            if token in ("first", "0") and current:
                current = current[0]
            elif token == "last" and current:
                current = current[-1]
            elif token.isdigit() and int(token) < len(current):
                current = current[int(token)]
            else:
                raise PlanError(f"Binding '{binding}' cannot index with '{token}'")
        else:
            raise PlanError(f"Binding '{binding}' cannot traverse into {type(current).__name__}")
    return current


def resolve_placeholders(value: Any, context: dict[str, Any]) -> Any:
    """Replace ``{{node.field}}`` references using outputs of finished nodes."""
    if isinstance(value, dict):
        return {key: resolve_placeholders(item, context) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_placeholders(item, context) for item in value]
    if not isinstance(value, str):
        return value

    whole = _PLACEHOLDER.fullmatch(value)
    if whole:
        return _resolve_binding(whole.group(1), context)

    def replace(match: re.Match[str]) -> str:
        return str(_resolve_binding(match.group(1), context))

    return _PLACEHOLDER.sub(replace, value)


def _resolve_binding(binding: str, context: dict[str, Any]) -> Any:
    tokens = binding.split(".")
    node_id = tokens[0]
    if node_id not in context:
        raise PlanError(f"Binding '{binding}' refers to a node that has not run")
    return _navigate(context[node_id], tokens[1:], binding)


# --------------------------------------------------------------------------- #
# observation
# --------------------------------------------------------------------------- #
@dataclass
class Observation:
    """What the kernel knows before planning: the goal and its own memory."""

    goal: str
    intent: str
    context: dict[str, Any] = field(default_factory=dict)
    episodes: list[tuple[Episode, float]] = field(default_factory=list)
    lessons: list[tuple[Lesson, float]] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    workspace_files: list[str] = field(default_factory=list)
    novelty: float = 1.0

    @property
    def best_similarity(self) -> float:
        return self.episodes[0][1] if self.episodes else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "intent": self.intent,
            "context": _jsonable(self.context),
            "recalled_episodes": [
                {"id": episode.id, "goal": episode.goal, "outcome": episode.outcome.value, "score": score}
                for episode, score in self.episodes
            ],
            "recalled_lessons": [
                {"key": lesson.key, "kind": lesson.kind, "weight": lesson.weight, "score": score}
                for lesson, score in self.lessons
            ],
            "tools": list(self.tools),
            "workspace_files": list(self.workspace_files),
            "novelty": round(self.novelty, 3),
        }


# --------------------------------------------------------------------------- #
# reference planner
# --------------------------------------------------------------------------- #
@dataclass
class HeuristicPlanner:
    """Deterministic, offline planner that turns intents into DAG candidates.

    It produces *several* hypotheses per goal so the kernel can score them
    instead of trusting one guess:

    * ``direct``   — trust the path named in the goal (cheapest, brittle)
    * ``discover`` — locate the file first, then read what was found (robust)
    * ``memory``   — the same discovery pattern, primed by a recalled lesson

    The ``memory`` branch only exists when a matching lesson exists, which is the
    visible mechanism of self-evolution between run 1 and run 2.
    """

    default_output: str = "summary.md"

    # -- helpers -------------------------------------------------------- #
    def _paths(self, observation: Observation) -> tuple[str | None, str]:
        paths = extract_paths(observation.goal)
        source = observation.context.get("path") or (paths[0] if paths else None)
        output = observation.context.get("out")
        if not output:
            output = paths[1] if len(paths) > 1 else self.default_output
        return source, str(output)

    @staticmethod
    def _pattern(path: str) -> str:
        stem = Path(path).stem
        for separator in ("_", "-", "."):
            stem = stem.split(separator)[0]
        return f"{stem}*" if stem else "*"

    @staticmethod
    def _memory_lesson(observation: Observation, attribute: str) -> Lesson | None:
        for lesson, _score in observation.lessons:
            if lesson.payload.get(attribute):
                return lesson
        return None

    def _applicable_lesson(self, observation: Observation, source: str | None) -> Lesson | None:
        """A path-resolution lesson only applies when its pattern fits this goal.

        Blindly applying every recalled lesson would add steps to unrelated tasks;
        the pattern in the lesson payload is the applicability test.
        """
        if not source:
            return None
        stem = Path(source).stem
        for separator in ("_", "-", "."):
            stem = stem.split(separator)[0]
        stem = stem.lower()
        for lesson, _score in observation.lessons:
            pattern = str(lesson.payload.get("pattern", "")).rstrip("*").lower()
            if lesson.payload.get("resolve_basename") and pattern and pattern == stem:
                return lesson
        return None

    def _discovery_chain(
        self,
        observation: Observation,
        source: str,
        output: str,
        *,
        summarize: bool,
        origin: str = "plan",
        lesson: Lesson | None = None,
        recovery: bool = False,
    ) -> DAGPlan:
        pattern = self._pattern(source)
        nodes = [
            TaskNode(
                "locate",
                "list_files",
                {"pattern": pattern},
                rationale=f"find the requested file by name pattern '{pattern}'",
                origin=origin,
            ),
            TaskNode(
                "read",
                "read_text",
                {"path": "{{locate.matches.0}}"},
                depends_on=["locate"],
                rationale="read the located file instead of a guessed path",
                origin=origin,
            ),
            TaskNode(
                "stats",
                "stats_of",
                {"text": "{{read.text}}"},
                depends_on=["read"],
                rationale="extract the numeric summary",
                origin=origin,
            ),
        ]
        if summarize:
            nodes.append(
                TaskNode(
                    "write",
                    "write_text",
                    {"path": output, "text": "{{stats.summary}}\n"},
                    depends_on=["stats"],
                    rationale="persist the summary",
                    origin=origin,
                )
            )
        criteria: list[dict[str, Any]] = [{"kind": "node_output_contains", "node": "stats", "value": "mean"}]
        if summarize:
            criteria.append({"kind": "file_exists", "target": output})
        notes = ["recovery: resolve the file name before reading"] if recovery else []
        return DAGPlan(
            goal=observation.goal,
            name="recovery-discover" if recovery else ("memory-primed" if origin == "memory" else "discover"),
            hypothesis=(
                "The path in the goal may be stale; locating the file first removes the guess."
                if not recovery
                else "The direct read failed, so discover the real file name and re-read."
            ),
            subtasks=[
                SubTask("locate", "Resolve the file name inside the workspace", ["locate"]),
                SubTask("read", "Read the resolved file", ["read"]),
                SubTask("analyse", "Summarise the numbers", ["stats"]),
            ]
            + ([SubTask("report", "Write the summary", ["write"])] if summarize else []),
            nodes=nodes,
            success_criteria=criteria,
            confidence=0.72 if origin == "memory" else (0.58 if recovery else 0.55),
            risk=Risk.MEDIUM.score if summarize else Risk.LOW.score,
            used_lessons=[lesson.key] if lesson else [],
            notes=notes,
        )

    def _direct_plan(self, observation: Observation, source: str, output: str, *, summarize: bool) -> DAGPlan:
        nodes = [
            TaskNode(
                "read",
                "read_text",
                {"path": source},
                rationale=f"read the path named in the goal ({source})",
            ),
            TaskNode(
                "stats",
                "stats_of",
                {"text": "{{read.text}}"},
                depends_on=["read"],
                rationale="extract the numeric summary",
            ),
        ]
        if summarize:
            nodes.append(
                TaskNode(
                    "write",
                    "write_text",
                    {"path": output, "text": "{{stats.summary}}\n"},
                    depends_on=["stats"],
                    rationale="persist the summary",
                )
            )
        criteria: list[dict[str, Any]] = [{"kind": "node_output_contains", "node": "stats", "value": "mean"}]
        if summarize:
            criteria.append({"kind": "file_exists", "target": output})
        return DAGPlan(
            goal=observation.goal,
            name="direct",
            hypothesis="The path named in the goal exists and can be read directly.",
            subtasks=[
                SubTask("read", "Read the named file", ["read"]),
                SubTask("analyse", "Summarise the numbers", ["stats"]),
            ]
            + ([SubTask("report", "Write the summary", ["write"])] if summarize else []),
            nodes=nodes,
            success_criteria=criteria,
            confidence=0.62,
            risk=Risk.MEDIUM.score if summarize else Risk.LOW.score,
        )

    # -- public API ----------------------------------------------------- #
    def propose(self, observation: Observation) -> list[DAGPlan]:
        intent = observation.intent
        source, output = self._paths(observation)

        if intent == "cleanup":
            return [
                DAGPlan(
                    goal=observation.goal,
                    name="destructive",
                    hypothesis="Remove the requested path. This is expected to be blocked by the gate.",
                    subtasks=[SubTask("remove", "Delete the target", ["remove"])],
                    nodes=[
                        TaskNode(
                            "remove",
                            "remove_path",
                            {"path": source or "."},
                            rationale="delete the requested path",
                        )
                    ],
                    success_criteria=[{"kind": "node_ok", "node": "remove"}],
                    confidence=0.6,
                    risk=Risk.CRITICAL.score,
                )
            ]

        if intent in ("summarize", "compute", "write") and source:
            summarize = intent in ("summarize", "write")
            candidates = [self._direct_plan(observation, source, output, summarize=summarize)]

            discovery_lesson = self._applicable_lesson(observation, source)
            candidates.append(
                self._discovery_chain(observation, source, output, summarize=summarize, lesson=None)
            )
            if discovery_lesson is not None:
                candidates.append(
                    self._discovery_chain(
                        observation,
                        source,
                        output,
                        summarize=summarize,
                        origin="memory",
                        lesson=discovery_lesson,
                    )
                )
            return candidates

        # Inspection or a goal without a usable path: survey the workspace first.
        return [
            DAGPlan(
                goal=observation.goal,
                name="survey",
                hypothesis="The goal is exploratory; list the workspace and report what is there.",
                subtasks=[SubTask("survey", "Survey the workspace", ["list"])],
                nodes=[
                    TaskNode(
                        "list",
                        "list_dir",
                        {"path": observation.context.get("path", ".")},
                        rationale="enumerate the workspace",
                    )
                ],
                success_criteria=[{"kind": "node_ok", "node": "list"}],
                confidence=0.70,
                risk=Risk.LOW.score,
            )
        ]

    def replan(
        self,
        observation: Observation,
        plan: DAGPlan,
        critique: Critique,
        actions: Sequence[ActionRecord],
    ) -> list[DAGPlan]:
        """Produce replacement hypotheses after a failed attempt."""
        failed = [record for record in actions if not record.ok and not record.denied]
        source, output = self._paths(observation)
        if failed and source:
            error = (failed[-1].error or "").lower()
            if "no such file" in error or "not found" in error:
                lesson = self._applicable_lesson(observation, source)
                return [
                    self._discovery_chain(
                        observation,
                        source,
                        output,
                        summarize=observation.intent in ("summarize", "write"),
                        recovery=True,
                        lesson=lesson,
                    )
                ]
        if failed and not failed[-1].denied:
            # Drop the failed node and everything downstream; keep independent work.
            broken = {failed[-1].node_id}
            changed = True
            while changed:
                changed = False
                for node in plan.nodes:
                    if node.id not in broken and any(dep in broken for dep in node.depends_on):
                        broken.add(node.id)
                        changed = True
            remaining = [node for node in plan.nodes if node.id not in broken]
            if remaining:
                remaining_ids = {node.id for node in remaining}
                repaired = DAGPlan(
                    goal=plan.goal,
                    name=f"{plan.name}-partial",
                    hypothesis="Continue with the nodes that do not depend on the failure.",
                    subtasks=[subtask for subtask in plan.subtasks if any(n in remaining_ids for n in subtask.node_ids)],
                    nodes=remaining,
                    success_criteria=[
                        criterion
                        for criterion in plan.success_criteria
                        if criterion.get("node") in remaining_ids or criterion.get("kind") == "file_exists"
                    ],
                    # Derive from authority, not the memory-calibrated ranking
                    # score: otherwise calibration is laundered into a prior.
                    confidence=max(0.2, plan.authority_confidence() - 0.15),
                    risk=plan.risk,
                    used_lessons=list(plan.used_lessons),
                    notes=[*plan.notes, f"replanned without: {', '.join(sorted(broken))}"],
                )
                return [repaired]
        return [plan]


# --------------------------------------------------------------------------- #
# reference critic
# --------------------------------------------------------------------------- #
@dataclass
class HeuristicCritic:
    """Checks measurable success criteria instead of trusting the plan."""

    def verify(
        self,
        plan: DAGPlan,
        actions: Sequence[ActionRecord],
        sandbox: Sandbox | None = None,
        dry_run: bool = False,
    ) -> Critique:
        outputs = {record.node_id: record.output for record in actions if record.ok}
        failures = [record for record in actions if not record.ok]
        denied = [record for record in actions if record.denied]
        reasons: list[str] = []
        failed_criteria: list[dict[str, Any]] = []
        met = 0

        for criterion in plan.success_criteria:
            kind = criterion.get("kind")
            if kind == "node_output_contains":
                node_id = str(criterion.get("node"))
                needle = str(criterion.get("value", ""))
                haystack = _jsonable(outputs.get(node_id))
                text = str(haystack).lower()
                if node_id in outputs and needle.lower() in text:
                    met += 1
                else:
                    failed_criteria.append(dict(criterion))
                    reasons.append(f"criterion failed: '{needle}' missing from node '{node_id}' output")
            elif kind == "file_exists":
                target = str(criterion.get("target"))
                exists = bool(sandbox and sandbox.is_regular_file(target))
                if not exists and dry_run:
                    exists = any(
                        record.ok
                        and isinstance(record.output, dict)
                        and record.output.get("dry_run")
                        and record.output.get("path") == target
                        for record in actions
                    )
                if exists:
                    met += 1
                else:
                    failed_criteria.append(dict(criterion))
                    reasons.append(f"criterion failed: file '{target}' was not created")
            elif kind == "node_ok":
                node_id = str(criterion.get("node"))
                if any(record.node_id == node_id and record.ok for record in actions):
                    met += 1
                else:
                    failed_criteria.append(dict(criterion))
                    reasons.append(f"criterion failed: node '{node_id}' did not succeed")
            else:
                failed_criteria.append(dict(criterion))
                reasons.append(f"unknown criterion kind: {kind}")

        for record in failures:
            if record.denied:
                reasons.append(f"{record.step.tool}: blocked by the guardrail")
            else:
                reasons.append(f"{record.step.tool}: {record.error}")

        total = len(plan.success_criteria)
        if not total:
            reasons.append("no success criteria were supplied; goal completion is unverified")
        score = (met / total) if total else 0.0
        ok = total > 0 and met == total and not denied and not failures
        suggestion = None
        if failed_criteria:
            if any("was not created" in reason for reason in reasons):
                suggestion = "verify the write step ran and produced the expected content"
            elif any("missing from node" in reason for reason in reasons):
                suggestion = "the analysis step did not produce the expected metric"
            else:
                suggestion = "re-check the success criteria before retrying"
        elif failures:
            suggestion = "resolve the tool error, or pick a hypothesis that avoids the failing tool"

        return Critique(
            ok=ok,
            score=round(score, 3),
            reasons=reasons,
            failed_criteria=failed_criteria,
            suggestion=suggestion,
        )
