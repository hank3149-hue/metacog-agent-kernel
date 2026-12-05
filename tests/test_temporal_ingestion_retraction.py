"""Regression contracts for trusted ingestion and bitemporal retraction."""
from datetime import datetime, timedelta, timezone
import pytest
from metacog_agent.causal import CausalEdge, TemporalCausalGraph, TemporalEvent

BASE=datetime(2026,1,1,tzinfo=timezone.utc)
DAY=timedelta(days=1)


def test_trusted_ingestion_stamps_known_time_not_claimed_time():
    with TemporalCausalGraph(clock=lambda: BASE+2*DAY, require_recorded_at=True) as g:
        g.ingest_event(TemporalEvent('a','entity','create',BASE,'source',BASE))
        assert g.event('a',as_of=BASE+DAY) is None
        assert g.event('a',as_of=BASE+2*DAY).recorded_at == BASE+2*DAY


def test_retraction_is_append_only_and_asof_aware(tmp_path):
    path=tmp_path/'graph.sqlite'
    with TemporalCausalGraph(path,clock=lambda: BASE+2*DAY) as g:
        g.add_event(TemporalEvent('a','e','x',BASE,'f'))
        g.add_event(TemporalEvent('b','e','y',BASE,'f'))
        g.add_edge(CausalEdge('ab','a','b',0.9,BASE,'f'))
        assert len(g.outgoing('a',as_of=BASE+DAY))==1
        g.retract_edge('ab',reason='independently disproved',source='review')
        assert len(g.outgoing('a',as_of=BASE+DAY))==1
        assert g.outgoing('a',as_of=BASE+2*DAY)==[]
    with TemporalCausalGraph(path) as reopened:
        assert reopened.outgoing('a',as_of=BASE+3*DAY)==[]


def test_event_retraction_suppresses_edges_but_preserves_past():
    with TemporalCausalGraph(clock=lambda: BASE+3*DAY) as g:
        for key in ('a','b'):
            g.add_event(TemporalEvent(key,'e','x',BASE,'f'))
        g.add_edge(CausalEdge('ab','a','b',0.9,BASE,'f'))
        g.retract_event('b',reason='retracted evidence',source='review')
        assert g.event('b',as_of=BASE+DAY) is not None
        assert len(g.outgoing('a',as_of=BASE+DAY))==1
        assert g.event('b',as_of=BASE+3*DAY) is None
        assert g.outgoing('a',as_of=BASE+3*DAY)==[]


def test_retraction_requires_existing_record_and_reason():
    with TemporalCausalGraph(clock=lambda: BASE+DAY) as g:
        with pytest.raises(ValueError):
            g.retract_edge('missing',reason='no known item',source='review')
        g.add_event(TemporalEvent('a','e','x',BASE,'f'))
        with pytest.raises(ValueError):
            g.retract_event('a',reason='',source='review')
