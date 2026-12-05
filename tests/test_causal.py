import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from metacog_agent.causal import CausalEdge, TemporalCausalGraph, TemporalEvent

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
DAY = timedelta(days=1)


def make_event(key, at=NOW, recorded_at=None):
    return TemporalEvent(key, "workspace", "test", at, "fixture", recorded_at)


@pytest.fixture
def graph():
    with TemporalCausalGraph() as g:
        for key in ("a", "b", "c"):
            g.add_event(make_event(key))
        yield g


def test_persistence_and_provenance(tmp_path):
    path = tmp_path / "shared.sqlite"
    with TemporalCausalGraph(path) as graph:
        graph.add_event(make_event("a"))
        graph.add_event(make_event("b"))
        graph.add_edge(CausalEdge("ab", "a", "b", 0.8, NOW, "trace:1", "observed"))
    with TemporalCausalGraph(path) as graph:
        assert graph.event("a", as_of=NOW).source == "fixture"
        edge = graph.outgoing("a", as_of=NOW)[0].edge
        assert (edge.source, edge.evidence, edge.confidence) == ("trace:1", "observed", 0.8)


def test_visibility_excludes_future_knowledge(graph):
    graph.add_event(make_event("late", NOW, NOW + DAY))
    graph.add_edge(CausalEdge("ab", "a", "b", 1, NOW, "trace:1", recorded_at=NOW + DAY))
    graph.add_edge(CausalEdge("al", "a", "late", 1, NOW, "trace:2"))
    assert graph.event("late", as_of=NOW) is None
    assert graph.outgoing("a", as_of=NOW) == []
    assert len(graph.outgoing("a", as_of=NOW + DAY)) == 2


def test_decay_reorders_edges_and_ties_are_deterministic(graph):
    graph.add_edge(CausalEdge("old", "a", "b", 1, NOW, "f"))
    graph.add_edge(CausalEdge("new2", "a", "c", 0.7, NOW + DAY, "f"))
    graph.add_edge(CausalEdge("new1", "a", "c", 0.7, NOW + DAY, "f"))
    ranked = graph.outgoing("a", as_of=NOW + DAY, half_life_seconds=86400)
    assert [item.edge.id for item in ranked] == ["new1", "new2", "old"]
    assert ranked[-1].score == 0.5


def test_evidence_filter_and_half_open_validity(graph):
    graph.add_edge(CausalEdge("ab", "a", "b", 0.8, NOW, "p", "inferred", NOW + DAY))
    graph.add_edge(CausalEdge("ac", "a", "c", 0.7, NOW, "q", "observed"))
    assert len(graph.outgoing("a", as_of=NOW)) == 2
    assert [row.edge.id for row in graph.outgoing("a", as_of=NOW, allowed_evidence=("observed",))] == ["ac"]
    assert [row.edge.id for row in graph.outgoing("a", as_of=NOW + DAY)] == ["ac"]


@pytest.mark.parametrize("confidence", [-0.1, 1.1, float("inf"), float("nan"), True])
def test_invalid_confidence_rejected(graph, confidence):
    with pytest.raises(ValueError):
        graph.add_edge(CausalEdge("ab", "a", "b", confidence, NOW, "f"))


@pytest.mark.parametrize("half_life", [0, -1, float("inf"), float("nan"), True])
def test_invalid_half_life(graph, half_life):
    with pytest.raises(ValueError):
        graph.outgoing("a", as_of=NOW, half_life_seconds=half_life)


def test_naive_datetimes_and_provenance_rejected(graph):
    with pytest.raises(ValueError):
        graph.add_event(make_event("naive", NOW.replace(tzinfo=None)))
    with pytest.raises(ValueError):
        graph.add_event(TemporalEvent("valid_id", "entity", "kind", NOW, "  "))


def test_no_silent_overwrite_or_dangling_edges(graph):
    with pytest.raises(sqlite3.IntegrityError):
        graph.add_event(make_event("a"))
    with pytest.raises(ValueError):
        graph.add_edge(CausalEdge("ax", "a", "absent", 0.9, NOW, "f"))
    assert graph.event("a", as_of=NOW).entity == "workspace"


def test_reverse_timestamp_rejected(graph):
    graph.add_event(make_event("d", NOW + DAY))
    with pytest.raises(ValueError):
        graph.add_edge(CausalEdge("da", "d", "a", 0.9, NOW + DAY, "f"))
    with pytest.raises(ValueError):
        graph.add_edge(CausalEdge("ad", "a", "d", 0.9, NOW, "f"))


def test_offset_timestamps_normalize_to_utc(graph):
    east = timezone(timedelta(hours=9))
    graph.add_event(make_event("east", NOW.astimezone(east)))
    event = graph.event("east", as_of=NOW)
    assert event.at == NOW
    assert event.at.tzinfo == timezone.utc


def test_existing_episode_store_shares_file_without_migration(tmp_path):
    from metacog_agent import MemoryStore, MetacogKernel, Sandbox

    path = tmp_path / "memory.sqlite"
    (tmp_path / "sample.txt").write_text("content")
    with MemoryStore(path) as memory:
        report = MetacogKernel(sandbox=Sandbox(tmp_path, allow_write=False), memory=memory).run(
            "inspect the workspace"
        )
        assert report.ok
        with TemporalCausalGraph(path) as graph:
            graph.add_event(TemporalEvent("run", "sandbox", "run-complete", NOW, f"episode:{report.episode.id}"))
            assert graph.event("run", as_of=NOW).source == f"episode:{report.episode.id}"
            assert graph.outgoing("run", as_of=NOW) == []  # A run never establishes causality by itself.
        assert memory.get_episode(report.episode.id).outcome == report.episode.outcome
    with TemporalCausalGraph(path) as reopened:
        assert reopened.event("run", as_of=NOW).kind == "run-complete"
