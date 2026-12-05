from datetime import datetime, timezone

import pytest

from metacog_agent.causal import CausalEdge, TemporalCausalGraph, TemporalEvent
from metacog_agent.scenario import Intervention, ScenarioMapper

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def graph():
    with TemporalCausalGraph() as graph:
        for key in ("a", "b", "c", "d"):
            graph.add_event(TemporalEvent(key, "fixture", "test", NOW, "test"))
        graph.add_edge(CausalEdge("ab", "a", "b", 0.9, NOW, "test", "observed"))
        graph.add_edge(CausalEdge("ac", "a", "c", 0.5, NOW, "test", "inferred"))
        graph.add_edge(CausalEdge("bd", "b", "d", 0.8, NOW, "test", "assumed"))
        graph.add_edge(CausalEdge("cd", "c", "d", 0.4, NOW, "test", "observed"))
        graph.add_edge(CausalEdge("da", "d", "a", 1, NOW, "test", "assumed"))
        yield graph


def test_scores_and_physical_graph_unchanged(graph):
    mapper = ScenarioMapper(graph)
    baseline = mapper.simulate([Intervention("a")], as_of=NOW)
    changed = mapper.simulate([Intervention("a"), Intervention("b", False)], as_of=NOW)
    assert baseline.hypothetical and changed.hypothetical
    assert baseline.paths[1].score == pytest.approx(0.72)
    assert ("a", "b", "d") in [path.events for path in baseline.paths]
    assert all("b" not in path.events for path in changed.paths)
    assert baseline == mapper.simulate([Intervention("a")], as_of=NOW)


def test_bounded_beam_and_depth_marks_truncation(graph):
    result = ScenarioMapper(graph).simulate([Intervention("a")], as_of=NOW, beam_width=1, max_depth=1)
    assert result.paths[0].events == ("a", "b")
    assert len(result.paths) == 1
    assert result.examined == 2
    assert result.pruned == 1
    assert result.truncated


def test_fanout_limit_marks_truncation(graph):
    result = ScenarioMapper(graph).simulate([Intervention("a")], as_of=NOW, max_edges_per_event=1)
    assert result.paths[0].events == ("a", "b")
    assert result.truncated


def test_evidence_filter_excludes_assumed_links(graph):
    result = ScenarioMapper(graph).simulate([Intervention("a")], as_of=NOW, allowed_evidence=("observed",))
    assert [path.events for path in result.paths] == [("a", "b")]


def test_cycle_is_not_explored_and_threshold_pruning(graph):
    result = ScenarioMapper(graph).simulate([Intervention("a")], as_of=NOW, max_depth=5, min_score=.3)
    assert all(len(path.events) == len(set(path.events)) for path in result.paths)
    assert result.pruned == 2


@pytest.mark.parametrize("interventions", [[], [Intervention("a", False)], [Intervention("absent")],
                         [Intervention("a"), Intervention("a", False)]])
def test_invalid_interventions(graph, interventions):
    with pytest.raises(ValueError):
        ScenarioMapper(graph).simulate(interventions, as_of=NOW)


@pytest.mark.parametrize("kwargs", [{"beam_width": 0}, {"max_depth": 17}, {"min_score": float("nan")},
                                    {"max_edges_per_event": 0}])
def test_invalid_budgets(graph, kwargs):
    with pytest.raises(ValueError):
        ScenarioMapper(graph).simulate([Intervention("a")], as_of=NOW, **kwargs)


def test_hypotheses_share_budget_and_report_distinct_results(graph):
    from metacog_agent.scenario import ScenarioHypothesis

    comparison = ScenarioMapper(graph).compare([
        ScenarioHypothesis("baseline", (Intervention("a"),)),
        ScenarioHypothesis("without b", (Intervention("a"), Intervention("b", False))),
    ], as_of=NOW, max_depth=1)
    assert comparison.hypothetical and comparison.baseline == "baseline"
    normal, without_b = (item for _, item in comparison.results)
    assert [path.events for path in normal.paths] == [("a", "b"), ("a", "c")]
    assert [path.events for path in without_b.paths] == [("a", "c")]
