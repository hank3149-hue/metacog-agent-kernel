"""Deterministic, bounded scenario-network traversal (not causal identification)."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

from .causal import Evidence, TemporalCausalGraph


@dataclass(frozen=True)
class Intervention:
    """Seed an historical event as active or suppress it in a hypothetical world."""
    event_id: str
    active: bool = True


@dataclass(frozen=True)
class ScenarioPath:
    events: tuple[str, ...]
    edges: tuple[str, ...]
    score: float


@dataclass(frozen=True)
class ScenarioResult:
    interventions: tuple[Intervention, ...]
    paths: tuple[ScenarioPath, ...]
    examined: int
    pruned: int
    truncated: bool
    hypothetical: bool = True


@dataclass(frozen=True)
class ScenarioHypothesis:
    name: str
    interventions: tuple[Intervention, ...]


@dataclass(frozen=True)
class ScenarioComparison:
    baseline: str
    results: tuple[tuple[str, ScenarioResult], ...]
    hypothetical: bool = True


class ScenarioMapper:
    """Apply explicit what-if interventions and rank reachable paths.

    Path scores multiply decayed edge weights for ranking only. Suppression
    removes paths through a node, not effects from the real world. Truncation
    is explicit: absent paths need not be absent from the graph.
    """

    def __init__(self, graph: TemporalCausalGraph) -> None:
        self.graph = graph

    def compare(
        self, hypotheses: Sequence[ScenarioHypothesis], *, as_of: datetime,
        max_depth: int = 3, beam_width: int = 8, min_score: float = 0.05,
        half_life_seconds: float | None = None, max_edges_per_event: int = 32,
        allowed_evidence: tuple[Evidence, ...] = ("observed", "inferred", "assumed"),
    ) -> ScenarioComparison:
        """Run independent hypotheses with the same snapshot time and budgets.

        The first named hypothesis is the baseline for the caller's comparison.
        Results are not estimates of causal effects; absence can reflect pruning.
        """
        if not 2 <= len(hypotheses) <= 8:
            raise ValueError("provide between two and eight hypotheses")
        names = [hypothesis.name for hypothesis in hypotheses]
        if any(not isinstance(name, str) or not name.strip() for name in names) or len(set(names)) != len(names):
            raise ValueError("hypothesis names must be unique and nonempty")
        results = tuple((hypothesis.name, self.simulate(
            hypothesis.interventions, as_of=as_of, max_depth=max_depth, beam_width=beam_width,
            min_score=min_score, half_life_seconds=half_life_seconds,
            max_edges_per_event=max_edges_per_event, allowed_evidence=allowed_evidence,
        )) for hypothesis in hypotheses)
        return ScenarioComparison(names[0], results)

    def simulate(
        self, interventions: Sequence[Intervention], *, as_of: datetime, max_depth: int = 3,
        beam_width: int = 8, min_score: float = 0.05, half_life_seconds: float | None = None,
        max_edges_per_event: int = 32,
        allowed_evidence: tuple[Evidence, ...] = ("observed", "inferred", "assumed"),
    ) -> ScenarioResult:
        if (type(max_depth) is not int or not 1 <= max_depth <= 16
                or type(beam_width) is not int or not 1 <= beam_width <= 64
                or type(max_edges_per_event) is not int or not 1 <= max_edges_per_event <= 128):
            raise ValueError("unsupported simulation budget")
        if isinstance(min_score, bool) or not math.isfinite(min_score) or not 0 <= min_score <= 1:
            raise ValueError("min_score must be finite and in [0, 1]")
        if as_of.utcoffset() is None:
            raise ValueError("use a timezone-aware datetime")
        if half_life_seconds is not None and (
            isinstance(half_life_seconds, bool) or not math.isfinite(half_life_seconds) or half_life_seconds <= 0
        ):
            raise ValueError("half life must be finite and positive")
        if any(item not in ("observed", "inferred", "assumed") for item in allowed_evidence):
            raise ValueError("unsupported evidence class")
        if not 1 <= len(interventions) <= 64:
            raise ValueError("provide between one and 64 interventions")
        states: dict[str, bool] = {}
        for intervention in interventions:
            if type(intervention.active) is not bool:
                raise ValueError("intervention state must be boolean")
            if self.graph.event(intervention.event_id, as_of=as_of) is None:
                raise ValueError(f"event is not visible: {intervention.event_id}")
            if intervention.event_id in states:
                raise ValueError("duplicate or conflicting intervention on the same event")
            states[intervention.event_id] = intervention.active
        normalized = tuple(Intervention(key, value) for key, value in sorted(states.items()))
        suppressed = {key for key, active in states.items() if not active}
        frontier = [ScenarioPath((key,), (), 1.0) for key, active in sorted(states.items()) if active]
        if not frontier:
            raise ValueError("provide at least one active event to seed traversal")
        examined = 0
        pruned = max(0, len(frontier) - beam_width)
        truncated = pruned > 0
        frontier = frontier[:beam_width]
        kept: list[ScenarioPath] = []
        for depth in range(max_depth):
            expanded = []
            for path in frontier:
                outgoing = self.graph.outgoing(
                    path.events[-1], as_of=as_of, half_life_seconds=half_life_seconds,
                    allowed_evidence=allowed_evidence, limit=max_edges_per_event + 1,
                )
                if len(outgoing) > max_edges_per_event:
                    truncated = True
                    pruned += 1  # Lower bound; query intentionally does not count unseen edges.
                for item in outgoing[:max_edges_per_event]:
                    examined += 1
                    score = path.score * item.score
                    target = item.edge.effect
                    if target in suppressed or target in path.events or score < min_score:
                        pruned += 1
                        continue
                    expanded.append(ScenarioPath(path.events + (target,), path.edges + (item.edge.id,), score))
            expanded.sort(key=lambda p: (-p.score, p.events, p.edges))
            if len(expanded) > beam_width:
                truncated = True
                pruned += len(expanded) - beam_width
            frontier = expanded[:beam_width]
            kept.extend(frontier)
            if not frontier:
                break
            if depth + 1 == max_depth:
                truncated = truncated or any(self.graph.outgoing(
                    path.events[-1], as_of=as_of, allowed_evidence=allowed_evidence, limit=1,
                ) for path in frontier)
        kept.sort(key=lambda p: (-p.score, p.events, p.edges))
        return ScenarioResult(normalized, tuple(kept), examined, pruned, truncated)
