"""Planner: intent, decomposition, DAG ordering, bindings and branch selection."""

from __future__ import annotations

import pytest

from metacog_agent.models import Lesson
from metacog_agent.planner import (
    DAGPlan,
    HeuristicPlanner,
    Observation,
    PlanError,
    TaskNode,
    classify_intent,
    extract_paths,
    resolve_placeholders,
)


def test_classify_intent_covers_core_verbs():
    assert classify_intent("Summarize the sales numbers in data/sales.csv") == "summarize"
    assert classify_intent("Compute the average latency") == "compute"
    assert classify_intent("Inspect the workspace and list the files") == "inspect"
    assert classify_intent("Delete everything in data") == "cleanup"
    assert classify_intent("Write a poem about autumn") == "write"
    assert classify_intent("Hello there") == "generic"


def test_sum_is_not_confused_with_summary():
    assert classify_intent("Summarize the file") == "summarize"


def test_extract_paths_keeps_order_and_dedupes():
    paths = extract_paths("Read notes.md and write digest.md, then notes.md again")
    assert paths == ["notes.md", "digest.md"]


def test_dag_order_is_topological_and_depth_is_critical_path():
    plan = DAGPlan(
        goal="g",
        name="p",
        hypothesis="h",
        nodes=[
            TaskNode("write", "write_text", depends_on=["stats"]),
            TaskNode("read", "read_text"),
            TaskNode("stats", "stats_of", depends_on=["read"]),
        ],
    )
    assert [node.id for node in plan.order()] == ["read", "stats", "write"]
    assert plan.depth() == 3


def test_dag_detects_cycles():
    plan = DAGPlan(
        goal="g",
        name="p",
        hypothesis="h",
        nodes=[TaskNode("a", "read_text", depends_on=["b"]), TaskNode("b", "read_text", depends_on=["a"])],
    )
    with pytest.raises(PlanError):
        plan.order()


def test_dag_detects_unknown_dependency():
    plan = DAGPlan(
        goal="g",
        name="p",
        hypothesis="h",
        nodes=[TaskNode("a", "read_text", depends_on=["ghost"])],
    )
    with pytest.raises(PlanError):
        plan.order()


def test_placeholders_resolve_nested_bindings_and_lists():
    context = {"locate": {"matches": ["data/a.txt", "data/b.txt"]}, "read": {"text": "hello"}}
    assert resolve_placeholders("{{locate.matches.0}}", context) == "data/a.txt"
    assert resolve_placeholders("{{locate.matches.first}}", context) == "data/a.txt"
    assert resolve_placeholders("path={{locate.matches.1}}", context) == "path=data/b.txt"
    assert resolve_placeholders({"text": "{{read.text}}"}, context) == {"text": "hello"}


def test_placeholder_for_unfinished_node_raises():
    with pytest.raises(PlanError):
        resolve_placeholders("{{nope.value}}", {})


def test_placeholders_reject_missing_keys():
    with pytest.raises(PlanError):
        resolve_placeholders("{{read.missing}}", {"read": {"text": "x"}})


def _observation(goal: str, lessons=()) -> Observation:
    return Observation(
        goal=goal,
        intent=classify_intent(goal),
        context={},
        episodes=[],
        lessons=list(lessons),
        tools=["list_files", "read_text", "stats_of", "write_text"],
    )


def test_propose_returns_multiple_branches():
    observation = _observation("Summarize the numbers in data/sales.csv")
    names = {plan.name for plan in HeuristicPlanner().propose(observation)}
    assert names == {"direct", "discover"}


def test_memory_lesson_adds_memory_primed_branch():
    lesson = Lesson(
        key="policy:resolve-missing:read_text",
        kind="policy",
        trigger="missing sales",
        advice="locate first",
        weight=0.7,
        successes=1,
        payload={"intent": "summarize", "resolve_basename": True, "pattern": "sales*"},
    )
    observation = _observation("Summarize the numbers in data/sales.csv", [(lesson, 0.8)])
    plans = {plan.name: plan for plan in HeuristicPlanner().propose(observation)}
    assert "memory-primed" in plans
    assert plans["memory-primed"].used_lessons == [lesson.key]
    assert plans["memory-primed"].confidence > plans["discover"].confidence


def test_lesson_does_not_apply_to_unrelated_pattern():
    lesson = Lesson(
        key="policy:resolve-missing:read_text",
        kind="policy",
        trigger="missing sales",
        advice="locate first",
        weight=0.9,
        successes=1,
        payload={"intent": "summarize", "resolve_basename": True, "pattern": "sales*"},
    )
    observation = _observation("Summarize the numbers in metrics.txt", [(lesson, 0.9)])
    names = {plan.name for plan in HeuristicPlanner().propose(observation)}
    assert "memory-primed" not in names


def test_destructive_goal_has_critical_risk_plan():
    plans = HeuristicPlanner().propose(_observation("Delete everything in data"))
    assert plans[0].risk >= 0.9
    assert plans[0].nodes[0].tool == "remove_path"


def test_replan_after_missing_file_builds_discovery_chain():
    observation = _observation("Summarize the numbers in data/sales.csv")
    plan = HeuristicPlanner().propose(observation)[0]
    from metacog_agent.models import ActionRecord, Critique, Step

    failed = ActionRecord(
        step=Step("read_text", {"path": "data/sales.csv"}),
        ok=False,
        node_id="read",
        error="No such file: data/sales.csv",
    )
    replanned = HeuristicPlanner().replan(observation, plan, Critique(ok=False, score=0.0), [failed])
    assert replanned[0].name == "recovery-discover"
    assert [node.tool for node in replanned[0].order()] == ["list_files", "read_text", "stats_of", "write_text"]
