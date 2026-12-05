"""Dual memory: recall ranking, lesson extraction, reinforcement and forgetting."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from metacog_agent.memory import MemoryStore, derive_lessons, tokenize
from metacog_agent.models import ActionRecord, Critique, Episode, Lesson, Outcome, Step


def _episode(episode_id: str, goal: str, reward: float = 1.0, outcome: Outcome = Outcome.SUCCESS) -> Episode:
    return Episode(
        id=episode_id,
        goal=goal,
        outcome=outcome,
        reward=reward,
        confidence=0.7,
        steps=[{"tool": "read_text", "ok": True}],
        criteria_met=1,
        criteria_total=1,
    )


def _failed_read(path: str) -> ActionRecord:
    return ActionRecord(
        step=Step("read_text", {"path": path}),
        ok=False,
        node_id="read",
        error=f"No such file: {path}",
    )


def test_tokenize_drops_stopwords_and_stems():
    tokens = tokenize("The sales numbers of the reports")
    assert "sale" in tokens  # crude plural stem
    assert "report" in tokens
    assert "the" not in tokens


def test_recall_ranks_similar_episode_first(memory):
    memory.add_episode(_episode("a", "Summarize the sales numbers in data/sales.csv"))
    memory.add_episode(_episode("b", "Delete the temporary build directory"))
    recalled = memory.recall_episodes("summarize sales numbers")
    assert recalled
    assert recalled[0][0].id == "a"
    assert recalled[0][1] > (recalled[1][1] if len(recalled) > 1 else 0)


def test_recall_of_empty_memory_is_empty(memory):
    assert memory.recall_episodes("anything") == []
    assert memory.recall_lessons("anything") == []


def test_missing_path_failure_yields_resolution_policy():
    actions = [_failed_read("data/sales.csv")]
    lessons = derive_lessons(
        "Summarize sales", "summarize", actions, Critique(ok=False, score=0.0), success=False
    )
    policy = next(lesson for lesson in lessons if lesson.kind == "policy")
    assert policy.payload["resolve_basename"] is True
    assert policy.payload["pattern"] == "sales*"
    assert "list_files" in policy.advice


def test_successful_run_yields_skill_lesson():
    actions = [
        ActionRecord(step=Step("read_text", {"path": "m.txt"}), ok=True, node_id="read", output={"text": "1"}),
        ActionRecord(step=Step("stats_of", {"text": "1"}), ok=True, node_id="stats", output={"mean": 1}),
    ]
    lessons = derive_lessons("Summarize m.txt", "summarize", actions, Critique(ok=True, score=1.0), success=True)
    skill = next(lesson for lesson in lessons if lesson.kind == "skill")
    assert skill.payload["steps"] == ["read_text", "stats_of"]
    assert skill.key.startswith("skill:summarize:")


def test_recovery_after_failure_creates_stronger_skill():
    actions = [
        _failed_read("data/sales.csv"),
        ActionRecord(step=Step("list_files", {}), ok=True, node_id="locate", output={"matches": ["a"]}),
    ]
    lessons = derive_lessons("Summarize sales", "summarize", actions, Critique(ok=True, score=1.0), success=True)
    recovery = next(lesson for lesson in lessons if lesson.key.startswith("skill:recovery"))
    assert recovery.weight >= 0.7


def test_denied_action_creates_approval_policy():
    denied = ActionRecord(
        step=Step("remove_path", {"path": "data"}),
        ok=False,
        denied=True,
        error="blocked by policy",
    )
    lessons = derive_lessons("Delete data", "cleanup", [denied], Critique(ok=False, score=0.0), success=False)
    assert any(lesson.payload.get("requires_approval") for lesson in lessons)


def test_upsert_merges_evidence_and_raises_weight(memory):
    base = Lesson(key="policy:x", kind="policy", trigger="t", advice="a", weight=0.6, successes=1)
    merged = memory.upsert_lesson(base)
    assert merged.weight == 0.6
    again = Lesson(key="policy:x", kind="policy", trigger="t", advice="a longer advice", weight=0.6, successes=1)
    merged = memory.upsert_lesson(again)
    assert merged.successes == 2
    assert merged.weight > 0.6
    assert merged.advice == "a longer advice"


def test_reinforce_moves_weight_both_ways(memory):
    memory.upsert_lesson(Lesson(key="skill:y", kind="skill", trigger="t", advice="a", weight=0.5, successes=1))
    up = memory.reinforce("skill:y", True)
    assert up is not None and up.weight > 0.5 and up.successes == 2
    down = memory.reinforce("skill:y", False)
    assert down is not None and down.weight < up.weight and down.failures == 1
    assert memory.reinforce("missing", True) is None


def test_decay_reduces_stale_lesson_weight(memory):
    old = (datetime.now(timezone.utc) - timedelta(days=60)).isoformat()
    lesson = Lesson(key="skill:old", kind="skill", trigger="t", advice="a", weight=0.8, successes=1, last_seen=old)
    memory.upsert_lesson(lesson)
    touched = memory.decay(halflife_days=30)
    assert touched == 1
    assert memory.get_lesson("skill:old").weight < 0.3


def test_forget_drops_low_weight_lessons(memory):
    memory.upsert_lesson(Lesson(key="skill:weak", kind="skill", trigger="t", advice="a", weight=0.01, successes=1))
    memory.upsert_lesson(Lesson(key="skill:strong", kind="skill", trigger="t", advice="a", weight=0.9, successes=1))
    removed = memory.forget(min_weight=0.05)
    assert removed == 1
    assert memory.get_lesson("skill:weak") is None
    assert memory.get_lesson("skill:strong") is not None


def test_stats_summarise_the_store(memory):
    memory.add_episode(_episode("a", "summarize sales"))
    memory.add_episode(_episode("b", "delete build", reward=0.0, outcome=Outcome.FAILURE))
    memory.upsert_lesson(Lesson(key="skill:x", kind="skill", trigger="t", advice="a", weight=0.5, successes=1))
    stats = memory.stats()
    assert stats["episodes"] == 2
    assert stats["lessons"] == 1
    assert stats["skills"] == 1
    assert stats["success_rate"] == 0.5
    assert "read_text" in stats["tool_usage"]


def test_sqlite_store_persists_between_instances(tmp_path):
    path = tmp_path / "memory.sqlite"
    first = MemoryStore(path)
    first.add_episode(_episode("persisted", "summarize sales"))
    first.upsert_lesson(Lesson(key="skill:p", kind="skill", trigger="t", advice="a", weight=0.5, successes=1))
    first.close()

    second = MemoryStore(path)
    try:
        assert second.get_episode("persisted") is not None
        assert second.stats()["episodes"] == 1
        assert second.stats()["lessons"] == 1
    finally:
        second.close()


def test_export_contains_both_memories(memory):
    memory.add_episode(_episode("a", "summarize sales"))
    memory.upsert_lesson(Lesson(key="skill:x", kind="skill", trigger="t", advice="a", weight=0.5, successes=1))
    exported = memory.export()
    assert exported["episodes"][0]["id"] == "a"
    assert exported["lessons"][0]["key"] == "skill:x"
    markdown = memory.export_markdown()
    assert "Metacog memory report" in markdown
    assert "skill:x" in markdown
