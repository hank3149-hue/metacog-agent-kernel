"""Trace serialisation: every event parses, the report carries the key sections."""

from __future__ import annotations

import json

from metacog_agent.trace import RunTrace


def test_jsonl_events_are_valid_and_ordered():
    trace = RunTrace(run_id="run-test", goal="do something")
    trace.emit("observe", "observation", novelty=0.5)
    trace.emit("act", "gate", decision={"decision": "allow"})
    lines = trace.to_jsonl().strip().splitlines()
    events = [json.loads(line) for line in lines]
    assert [event["seq"] for event in events] == [1, 2]
    assert events[0]["stage"] == "observe"
    assert events[1]["decision"]["decision"] == "allow"
    assert all(event["run_id"] == "run-test" for event in events)


def test_markdown_report_has_all_sections(tmp_path):
    trace = RunTrace(run_id="run-md", goal="summarize metrics")
    trace.emit("observe", "observation", novelty=0.2)
    trace.data.update(
        {
            "outcome": "success",
            "reward": 1.0,
            "confidence": 0.8,
            "attempts": 1,
            "budget": {"steps": 3, "tool_calls": 3, "tokens": 120, "elapsed_s": 0.1},
            "hypotheses": [
                {"name": "direct", "confidence": 0.62, "expected_value": 0.44, "chosen": True},
            ],
            "plan": {
                "name": "direct",
                "hypothesis": "the file exists",
                "nodes": [
                    {"id": "read", "tool": "read_text", "depends_on": [], "origin": "plan", "status": "done"},
                ],
            },
            "actions": [
                {"node_id": "read", "tool": "read_text", "risk": "low", "ok": True, "duration_ms": 1.0},
            ],
            "critique": {"ok": True, "score": 1.0, "reasons": [], "reflection": "criteria satisfied"},
            "lessons": [
                {"key": "skill:summarize:read", "kind": "skill", "weight": 0.6, "advice": "read then analyse"},
            ],
        }
    )
    report = trace.to_markdown()
    for heading in (
        "# Run report",
        "## Budget",
        "## Hypotheses considered",
        "## Plan DAG",
        "## Actions",
        "## Verification & self-reflection",
        "## Lessons written to memory",
        "## Stage timeline",
    ):
        assert heading in report

    path = trace.write_markdown(tmp_path / "report.md")
    assert path.read_text(encoding="utf-8") == report
