"""Data-model behaviour: rewards, risk tiers and JSON round-trips."""

from __future__ import annotations

from metacog_agent.models import Episode, Lesson, Outcome, Risk


def test_outcome_rewards_are_ordered():
    assert Outcome.SUCCESS.reward == 1.0
    assert Outcome.PARTIAL.reward == 0.4
    assert Outcome.FAILURE.reward == 0.0
    assert Outcome.SUCCESS.reward > Outcome.PARTIAL.reward > Outcome.FAILURE.reward


def test_risk_from_score_maps_to_tiers():
    assert Risk.from_score(0.0) is Risk.LOW
    assert Risk.from_score(0.29) is Risk.LOW
    assert Risk.from_score(0.30) is Risk.MEDIUM
    assert Risk.from_score(0.60) is Risk.HIGH
    assert Risk.from_score(0.99) is Risk.CRITICAL
    assert Risk.CRITICAL.score > Risk.HIGH.score > Risk.MEDIUM.score > Risk.LOW.score


def test_episode_roundtrip_preserves_fields():
    episode = Episode(
        id="run-1",
        goal="Summarize metrics.txt",
        outcome=Outcome.SUCCESS,
        reward=1.0,
        confidence=0.72,
        steps=[{"tool": "read_text", "ok": True}],
        criteria_met=2,
        criteria_total=2,
        lessons=["skill:summarize"],
        tags=["summarize"],
        context={"path": "metrics.txt"},
        intent="summarize",
    )
    restored = Episode.from_dict(episode.to_dict())
    assert restored.id == episode.id
    assert restored.outcome is Outcome.SUCCESS
    assert restored.context == {"path": "metrics.txt"}
    assert restored.intent == "summarize"
    assert restored.steps[0]["tool"] == "read_text"


def test_lesson_roundtrip_keeps_payload_and_counts():
    lesson = Lesson(
        key="policy:resolve-missing:read_text",
        kind="policy",
        trigger="missing file sales",
        advice="locate first",
        weight=0.68,
        successes=2,
        failures=1,
        payload={"pattern": "sales*"},
    )
    restored = Lesson.from_dict(lesson.to_dict())
    assert restored.evidence == 3
    assert restored.payload["pattern"] == "sales*"
    assert restored.weight == lesson.weight
