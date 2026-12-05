"""Temporal evidence graph. Recorded links are evidence claims, not causal proof."""
from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Callable

Evidence = Literal["observed", "inferred", "assumed"]


def _utc(value: datetime) -> float:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("use a timezone-aware datetime")
    return value.timestamp()


def _datetime(value: float) -> datetime:
    return datetime.fromtimestamp(value, timezone.utc)


def _nonempty(*values: str) -> None:
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError("identifier and provenance fields must be nonempty strings")


@dataclass(frozen=True)
class TemporalEvent:
    id: str
    entity: str
    kind: str
    at: datetime
    source: str
    recorded_at: datetime | None = None


@dataclass(frozen=True)
class CausalEdge:
    id: str
    cause: str
    effect: str
    confidence: float
    observed_at: datetime
    source: str
    evidence: Evidence = "assumed"
    valid_until: datetime | None = None
    recorded_at: datetime | None = None


@dataclass(frozen=True)
class RankedEdge:
    edge: CausalEdge
    score: float


class TemporalCausalGraph:
    """SQLite-backed, append-only IDs and half-open validity intervals.

    `as_of` governs event/edge time and excludes claims recorded in its future.
    Backfilled records should supply `recorded_at`; by default it is event time
    for imported fixtures. Edge evidence labels are declarations by the writer.
    """

    def __init__(self, path: str | Path = ":memory:", *, require_recorded_at: bool = False,
                 clock: Callable[[], datetime] | None = None) -> None:
        if type(require_recorded_at) is not bool:
            raise ValueError("require_recorded_at must be a boolean")
        self.require_recorded_at = require_recorded_at
        # Operator-owned clock. Do not derive ingestion time from model output.
        self._clock = clock if clock is not None else lambda: datetime.now(timezone.utc)
        if not callable(self._clock):
            raise ValueError("clock must be callable")
        self._db = sqlite3.connect(str(path))
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.create_function("mc_decay", 4, self._decay, deterministic=True)
        with self._db:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS mc_temporal_events (
                    id TEXT PRIMARY KEY, entity TEXT NOT NULL, kind TEXT NOT NULL,
                    at REAL NOT NULL, source TEXT NOT NULL, recorded_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mc_causal_edges (
                    id TEXT PRIMARY KEY,
                    cause TEXT NOT NULL REFERENCES mc_temporal_events(id),
                    effect TEXT NOT NULL REFERENCES mc_temporal_events(id),
                    confidence REAL NOT NULL, observed_at REAL NOT NULL,
                    source TEXT NOT NULL, evidence TEXT NOT NULL,
                    valid_until REAL, recorded_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS mc_edges_cause_time
                ON mc_causal_edges(cause, observed_at);
                CREATE TABLE IF NOT EXISTS mc_claim_retractions (
                    kind TEXT NOT NULL CHECK(kind IN ('event', 'edge')),
                    entity_id TEXT NOT NULL,
                    recorded_at REAL NOT NULL,
                    reason TEXT NOT NULL,
                    source TEXT NOT NULL,
                    PRIMARY KEY(kind, entity_id)
                );
            """)

    @staticmethod
    def _decay(confidence: float, observed_at: float, as_of: float, half_life: float | None) -> float:
        return confidence if half_life is None else confidence * 2 ** (-(as_of - observed_at) / half_life)

    def __enter__(self) -> TemporalCausalGraph:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._db.close()

    def ingest_event(self, event: TemporalEvent) -> None:
        """Capture system knowledge time at ingestion, ignoring caller claims."""
        stamped = replace(event, recorded_at=self._record_now())
        self.add_event(stamped)

    def ingest_edge(self, edge: CausalEdge) -> None:
        """Capture system knowledge time when accepting a causal *claim*."""
        stamped = replace(edge, recorded_at=self._record_now())
        self.add_edge(stamped)

    def _record_now(self) -> datetime:
        now = self._clock()
        _utc(now)
        return now

    def _retract(self, kind: str, key: str, *, reason: str, source: str) -> None:
        """Append a compensating claim; never rewrite historical evidence."""
        _nonempty(key, reason, source)
        at = _utc(self._record_now())
        table = 'mc_causal_edges' if kind == 'edge' else 'mc_temporal_events'
        with self._db:
            row = self._db.execute(f"SELECT recorded_at FROM {table} WHERE id = ?", (key,)).fetchone()
            if row is None:
                raise ValueError("cannot retract an unknown claim")
            if at < row[0]:
                raise ValueError("cannot retract before a claim was recorded")
            self._db.execute(
                "INSERT INTO mc_claim_retractions(kind, entity_id, recorded_at, reason, source) "
                "VALUES (?, ?, ?, ?, ?)", (kind, key, at, reason, source),
            )

    def retract_event(self, event_id: str, *, reason: str, source: str) -> None:
        self._retract('event', event_id, reason=reason, source=source)

    def retract_edge(self, edge_id: str, *, reason: str, source: str) -> None:
        self._retract('edge', edge_id, reason=reason, source=source)

    def add_event(self, event: TemporalEvent) -> None:
        # Opt-in bitemporal discipline: implicit event-time recording dates
        # can leak backfilled facts into historical as_of queries.
        if self.require_recorded_at and event.recorded_at is None:
            raise ValueError("recorded_at is required in strict provenance mode")
        _nonempty(event.id, event.entity, event.kind, event.source)
        event_at = _utc(event.at)
        recorded_at = _utc(event.recorded_at) if event.recorded_at is not None else event_at
        if recorded_at < event_at:
            raise ValueError("event cannot be recorded before its occurrence")
        with self._db:
            self._db.execute(
                "INSERT INTO mc_temporal_events VALUES (?, ?, ?, ?, ?, ?)",
                (event.id, event.entity, event.kind, event_at, event.source, recorded_at),
            )

    def event(self, event_id: str, *, as_of: datetime) -> TemporalEvent | None:
        ts = _utc(as_of)
        row = self._db.execute(
            "SELECT id, entity, kind, at, source, recorded_at FROM mc_temporal_events "
            "WHERE id = ? AND at <= ? AND recorded_at <= ? "
            "AND NOT EXISTS (SELECT 1 FROM mc_claim_retractions r "
            "WHERE r.kind='event' AND r.entity_id=mc_temporal_events.id AND r.recorded_at <= ?)",
            (event_id, ts, ts, ts),
        ).fetchone()
        if row is None:
            return None
        key, entity, kind, event_at, source, recorded_at = row
        return TemporalEvent(key, entity, kind, _datetime(event_at), source, _datetime(recorded_at))

    def add_edge(self, edge: CausalEdge) -> None:
        if self.require_recorded_at and edge.recorded_at is None:
            raise ValueError("recorded_at is required in strict provenance mode")
        _nonempty(edge.id, edge.cause, edge.effect, edge.source)
        if edge.evidence not in ("observed", "inferred", "assumed"):
            raise ValueError("unsupported evidence class")
        if isinstance(edge.confidence, bool) or not math.isfinite(edge.confidence) or not 0 <= edge.confidence <= 1:
            raise ValueError("confidence must be finite and in [0, 1]")
        if edge.cause == edge.effect:
            raise ValueError("self-edges are not supported")
        start = _utc(edge.observed_at)
        recorded = _utc(edge.recorded_at) if edge.recorded_at is not None else start
        end = _utc(edge.valid_until) if edge.valid_until is not None else None
        if recorded < start or (end is not None and end <= start):
            raise ValueError("invalid evidence time interval")
        with self._db:
            cause = self._db.execute("SELECT at FROM mc_temporal_events WHERE id = ?", (edge.cause,)).fetchone()
            effect = self._db.execute("SELECT at FROM mc_temporal_events WHERE id = ?", (edge.effect,)).fetchone()
            if cause is None or effect is None:
                raise ValueError("both edge endpoints must already exist")
            if cause[0] > effect[0] or effect[0] > start:
                raise ValueError("expected cause <= effect <= earliest evidence time")
            self._db.execute(
                "INSERT INTO mc_causal_edges VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (edge.id, edge.cause, edge.effect, edge.confidence, start,
                 edge.source, edge.evidence, end, recorded),
            )

    def outgoing(
        self, event_id: str, *, as_of: datetime, half_life_seconds: float | None = None,
        allowed_evidence: tuple[Evidence, ...] = ("observed", "inferred", "assumed"),
        limit: int = 100,
    ) -> list[RankedEdge]:
        ts = _utc(as_of)
        if half_life_seconds is not None and (
            isinstance(half_life_seconds, bool) or not math.isfinite(half_life_seconds) or half_life_seconds <= 0
        ):
            raise ValueError("half life must be finite and positive")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer in [1, 1000]")
        if any(item not in ("observed", "inferred", "assumed") for item in allowed_evidence):
            raise ValueError("unsupported evidence class")
        if not allowed_evidence:
            return []
        evidence_flags = tuple(kind in allowed_evidence for kind in ("observed", "inferred", "assumed"))
        rows = self._db.execute("""
            SELECT e.id, e.cause, e.effect, e.confidence, e.observed_at,
                   e.source, e.evidence, e.valid_until, e.recorded_at,
                   mc_decay(e.confidence, e.observed_at, ?, ?) AS score
            FROM mc_causal_edges e
            JOIN mc_temporal_events c ON e.cause = c.id
            JOIN mc_temporal_events f ON e.effect = f.id
            WHERE e.cause = ? AND e.observed_at <= ? AND e.recorded_at <= ?
              AND (e.valid_until IS NULL OR ? < e.valid_until)
              AND c.recorded_at <= ? AND f.recorded_at <= ?
              AND NOT EXISTS (SELECT 1 FROM mc_claim_retractions r
                              WHERE r.kind='edge' AND r.entity_id=e.id AND r.recorded_at <= ?)
              AND NOT EXISTS (SELECT 1 FROM mc_claim_retractions r
                              WHERE r.kind='event' AND r.entity_id=c.id AND r.recorded_at <= ?)
              AND NOT EXISTS (SELECT 1 FROM mc_claim_retractions r
                              WHERE r.kind='event' AND r.entity_id=f.id AND r.recorded_at <= ?)
              AND ((? AND e.evidence='observed') OR (? AND e.evidence='inferred')
                   OR (? AND e.evidence='assumed'))
            ORDER BY score DESC, e.id ASC LIMIT ?
        """, (ts, half_life_seconds, event_id, ts, ts, ts, ts, ts, ts, ts, ts, *evidence_flags, limit))
        return [
            RankedEdge(CausalEdge(key, cause, effect, confidence, _datetime(start), source, evidence,
                                  _datetime(end) if end is not None else None, _datetime(recorded)), score)
            for key, cause, effect, confidence, start, source, evidence, end, recorded, score in rows
        ]
