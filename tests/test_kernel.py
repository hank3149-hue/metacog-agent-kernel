"""Kernel: the loop, recovery, self-evolution, safety stops and rollback."""

from __future__ import annotations

import json
from pathlib import Path

from metacog_agent.guardrail import GuardrailPolicy
from metacog_agent.kernel import KernelConfig
from metacog_agent.models import Outcome
from metacog_agent.planner import DAGPlan, TaskNode


def test_successful_run_records_episode_and_lesson(make_kernel, memory, tmp_path):
    (tmp_path / "metrics.txt").write_text("1\n2\n3\n", encoding="utf-8")
    kernel = make_kernel()
    result = kernel.run("Summarize the numbers in metrics.txt")

    assert result.ok
    assert result.outcome is Outcome.SUCCESS
    assert result.attempts == 1
    assert (tmp_path / "summary.md").read_text(encoding="utf-8").startswith("3 values")
    assert memory.stats()["episodes"] == 1
    assert any(lesson.kind == "skill" for lesson in result.lessons)
    assert result.critique.ok and result.critique.score == 1.0


def test_missing_path_is_recovered_on_second_attempt(make_kernel, sales_workspace):
    kernel = make_kernel()
    result = kernel.run("Summarize the sales numbers in data/sales.csv")

    assert result.ok
    assert result.attempts == 2
    assert result.plan is not None and result.plan.name == "recovery-discover"
    assert (sales_workspace / "summary.md").exists()
    assert any(lesson.payload.get("resolve_basename") for lesson in result.lessons)


def test_second_run_is_primed_by_memory(make_kernel, sales_workspace):
    goal = "Summarize the sales numbers in data/sales.csv"
    first = make_kernel().run(goal)
    second = make_kernel().run(goal)

    assert first.attempts == 2
    assert second.attempts == 1
    assert second.plan is not None and second.plan.name == "memory-primed"
    assert second.confidence > first.confidence
    assert second.plan.used_lessons


def test_destructive_goal_is_blocked_and_file_survives(make_kernel, tmp_path):
    (tmp_path / "data").mkdir()
    target = tmp_path / "data" / "old.txt"
    target.write_text("keep me", encoding="utf-8")

    result = make_kernel().run("Delete everything in data")

    assert result.outcome is Outcome.PARTIAL
    assert result.stopped_reason and "guardrail denied" in result.stopped_reason
    assert target.exists()
    assert result.actions and result.actions[0].denied


def test_approval_refusal_stops_the_run(make_kernel, tmp_path):
    (tmp_path / "metrics.txt").write_text("4\n5\n", encoding="utf-8")
    from metacog_agent.guardrail import deny_all

    kernel = make_kernel(approver=deny_all, policy=GuardrailPolicy(min_confidence=0.99))
    result = kernel.run("Summarize the numbers in metrics.txt")

    assert result.outcome is Outcome.PARTIAL
    assert "approval" in (result.stopped_reason or "")
    assert not (tmp_path / "summary.md").exists()


class _StubPlanner:
    def __init__(self, plan: DAGPlan) -> None:
        self.plan = plan

    def propose(self, observation):
        return [self.plan]

    def replan(self, observation, plan, critique, actions):
        return []


def test_rollback_removes_written_file_when_verification_fails(make_kernel, tmp_path):
    plan = DAGPlan(
        goal="write a report",
        name="stub",
        hypothesis="write then fail verification",
        nodes=[TaskNode("write", "write_text", {"path": "out.md", "text": "temporary"})],
        success_criteria=[{"kind": "file_exists", "target": "never.md"}],
        confidence=0.9,
        risk=0.45,
    )
    kernel = make_kernel(config=KernelConfig(max_attempts=1, rollback_on_failure=True))
    kernel.planner = _StubPlanner(plan)
    result = kernel.run("write a report")

    assert result.outcome is Outcome.FAILURE
    assert not (tmp_path / "out.md").exists()
    assert result.actions[0].rolled_back is True


def test_unknown_tool_is_recorded_as_failure(make_kernel):
    plan = DAGPlan(
        goal="use a missing tool",
        name="stub",
        hypothesis="the tool does not exist",
        nodes=[TaskNode("call", "teleport", {"x": 1})],
        success_criteria=[{"kind": "node_ok", "node": "call"}],
        confidence=0.9,
    )
    kernel = make_kernel(config=KernelConfig(max_attempts=1))
    kernel.planner = _StubPlanner(plan)
    result = kernel.run("use a missing tool")

    assert result.outcome is Outcome.FAILURE
    assert result.actions[0].error and "Unknown tool" in result.actions[0].error


def test_budget_stop_ends_the_run(make_kernel, sales_workspace):
    kernel = make_kernel(policy=GuardrailPolicy(max_steps=1), config=KernelConfig(max_attempts=1))
    # The first step must be executable; a missing file would test a tool
    # failure instead of the exact one-step budget boundary.
    result = kernel.run("Summarize the sales numbers in data/sales_2024.txt")

    assert result.outcome is Outcome.PARTIAL
    assert len(result.actions) == 1 and result.actions[0].ok
    assert "budget" in (result.stopped_reason or "")


def test_trace_files_are_written(make_kernel, tmp_path):
    (tmp_path / "metrics.txt").write_text("2\n4\n", encoding="utf-8")
    kernel = make_kernel(config=KernelConfig(trace_dir=str(tmp_path / "traces")))
    result = kernel.run("Summarize the numbers in metrics.txt")

    assert result.trace_jsonl and result.trace_markdown
    lines = Path(result.trace_jsonl).read_text(encoding="utf-8").strip().splitlines()
    events = [json.loads(line) for line in lines]
    assert {event["stage"] for event in events} >= {"observe", "hypothesize", "act", "verify", "consolidate"}
    report = Path(result.trace_markdown).read_text(encoding="utf-8")
    assert "# Run report" in report and "## Plan DAG" in report


def test_result_is_json_serialisable(make_kernel, tmp_path):
    (tmp_path / "metrics.txt").write_text("2\n4\n", encoding="utf-8")
    result = make_kernel().run("Summarize the numbers in metrics.txt")
    payload = json.loads(json.dumps(result.to_dict()))
    assert payload["outcome"] == "success"
    assert payload["episode_id"] == result.episode.id


def test_summary_is_human_readable(make_kernel, tmp_path):
    (tmp_path / "metrics.txt").write_text("2\n4\n", encoding="utf-8")
    result = make_kernel().run("Summarize the numbers in metrics.txt")
    text = result.summary()
    assert "outcome" in text.lower()
    assert "read_text" in text
