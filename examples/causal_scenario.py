"""Compare two synthetic scenarios without an API key or writing real outcomes.

Run from the source tree: PYTHONPATH=src python examples/causal_scenario.py
"""
from datetime import datetime, timedelta, timezone

from metacog_agent.causal import CausalEdge, TemporalCausalGraph, TemporalEvent
from metacog_agent.scenario import Intervention, ScenarioHypothesis, ScenarioMapper


def main() -> None:
    at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with TemporalCausalGraph() as graph:
        fixture = "synthetic:workspace-recovery"
        events = ("stale-path", "discovery", "recover", "give-up")
        for offset, event in enumerate(events):
            graph.add_event(TemporalEvent(event, "workspace", event, at + timedelta(minutes=offset), fixture))
        as_of = at + timedelta(minutes=len(events))
        for key, cause, effect, weight, evidence in (
            ("s-d", "stale-path", "discovery", 0.9, "observed"),
            ("d-r", "discovery", "recover", 0.8, "inferred"),
            ("s-g", "stale-path", "give-up", 0.4, "assumed"),
        ):
            graph.add_edge(CausalEdge(key, cause, effect, weight, as_of, fixture, evidence))
        comparison = ScenarioMapper(graph).compare([
            ScenarioHypothesis("baseline", (Intervention("stale-path"),)),
            ScenarioHypothesis("no discovery", (Intervention("stale-path"), Intervention("discovery", False))),
        ], as_of=as_of, max_depth=2)
        for name, result in comparison.results:
            print(f"{name} (hypothetical; scores are ranks, not probabilities)")
            for path in result.paths:
                print(f"  {' -> '.join(path.events)}: {path.score:.2f}")


if __name__ == "__main__":
    main()
