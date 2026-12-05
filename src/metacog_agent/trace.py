"""Run traces: append-only JSONL events plus a human-readable Markdown report.

A trace is the audit trail of one run: what was observed, which hypotheses were
scored, what the gate decided for every action, what the critic found, and which
lessons were written back to memory. JSONL is for machines, Markdown for review.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import utcnow

__all__ = ["RunTrace"]


@dataclass
class RunTrace:
    run_id: str
    goal: str
    events: list[dict[str, Any]] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)

    def emit(self, stage: str, event: str, **payload: Any) -> dict[str, Any]:
        record = {
            "seq": len(self.events) + 1,
            "ts": utcnow(),
            "run_id": self.run_id,
            "stage": stage,
            "event": event,
            **_jsonable(payload),
        }
        self.events.append(record)
        return record

    # ------------------------------------------------------------------ #
    def to_jsonl(self) -> str:
        return "\n".join(json.dumps(event, ensure_ascii=False) for event in self.events) + "\n"

    def write_jsonl(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_jsonl(), encoding="utf-8")
        return target

    def write_markdown(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_markdown(), encoding="utf-8")
        return target

    # ------------------------------------------------------------------ #
    def to_markdown(self) -> str:
        data = self.data
        outcome = data.get("outcome", "unknown")
        badge = {"success": "SUCCESS", "partial": "PARTIAL", "failure": "FAILURE"}.get(outcome, outcome.upper())
        lines = [
            f"# Run report — `{self.run_id}`",
            "",
            f"**Goal:** {self.goal}",
            "",
            f"**Outcome:** `{badge}`  ·  reward {data.get('reward', 0):.2f}  ·  "
            f"confidence {data.get('confidence', 0):.2f}  ·  attempts {data.get('attempts', 0)}",
            "",
        ]
        if data.get("stopped_reason"):
            lines += [f"> Stopped early: {data['stopped_reason']}", ""]

        budget = data.get("budget") or {}
        lines += [
            "## Budget",
            "",
            "| metric | used | limit |",
            "| --- | --- | --- |",
            f"| steps | {budget.get('steps', 0)} | {budget.get('max_steps', '-')} |",
            f"| tool calls | {budget.get('tool_calls', 0)} | {budget.get('max_tool_calls', '-')} |",
            f"| tokens (est.) | {budget.get('tokens', 0)} | {budget.get('max_tokens', '-')} |",
            f"| seconds | {budget.get('elapsed_s', 0)} | {budget.get('max_seconds', '-')} |",
            "",
        ]

        rounds = data.get("hypothesis_rounds") or []
        if rounds:
            lines += [
                "## Hypotheses considered",
                "",
                "| round | phase | branch | confidence | expected value | chosen |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
            for round_item in rounds:
                for branch in round_item.get("alternatives") or []:
                    lines.append(
                        f"| {round_item.get('round', '')} | {round_item.get('phase', '')} | "
                        f"`{branch['name']}` | {branch['confidence']:.2f} | {branch['expected_value']:.3f} | "
                        f"{'yes' if branch.get('chosen') else ''} |"
                    )
            lines.append("")
        else:
            hypotheses = data.get("hypotheses") or []
            if hypotheses:
                lines += [
                    "## Hypotheses considered",
                    "",
                    "| branch | confidence | expected value | chosen |",
                    "| --- | --- | --- | --- |",
                ]
                for branch in hypotheses:
                    lines.append(
                        f"| `{branch['name']}` | {branch['confidence']:.2f} | {branch['expected_value']:.3f} | "
                        f"{'yes' if branch.get('chosen') else ''} |"
                    )
                lines.append("")

        plan = data.get("plan") or {}
        nodes = plan.get("nodes") or []
        if nodes:
            lines += [
                f"## Plan DAG — {plan.get('name', 'plan')}",
                "",
                f"*{plan.get('hypothesis', '')}*",
                "",
                "| node | tool | depends on | origin | status |",
                "| --- | --- | --- | --- | --- |",
            ]
            for node in nodes:
                depends = ", ".join(node.get("depends_on") or []) or "—"
                lines.append(
                    f"| `{node['id']}` | `{node['tool']}` | {depends} | {node.get('origin', 'plan')} | "
                    f"{node.get('status', 'pending')} |"
                )
            lines.append("")

        actions = data.get("actions") or []
        if actions:
            lines += [
                "## Actions",
                "",
                "| node | tool | risk | ok | ms | note |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
            for action in actions:
                note = action.get("error") or ""
                if action.get("denied"):
                    note = "denied by gate"
                if action.get("rolled_back"):
                    note = (note + " (rolled back)").strip()
                lines.append(
                    f"| `{action.get('node_id', '')}` | `{action['tool']}` | {action.get('risk', '-')} | "
                    f"{'yes' if action.get('ok') else 'no'} | {action.get('duration_ms', 0):.1f} | {note} |"
                )
            lines.append("")

        critique = data.get("critique") or {}
        if critique:
            lines += [
                "## Verification & self-reflection",
                "",
                f"* score: {critique.get('score', 0):.2f}",
                f"* result: {'passed' if critique.get('ok') else 'failed'}",
            ]
            for reason in critique.get("reasons") or []:
                lines.append(f"* {reason}")
            if critique.get("reflection"):
                lines += ["", f"> {critique['reflection']}"]
            lines.append("")

        lessons = data.get("lessons") or []
        if lessons:
            lines += [
                "## Lessons written to memory",
                "",
                "| key | kind | weight | advice |",
                "| --- | --- | --- | --- |",
            ]
            for lesson in lessons:
                lines.append(
                    f"| `{lesson['key']}` | {lesson['kind']} | {lesson['weight']:.2f} | {lesson['advice'][:120]} |"
                )
            lines.append("")

        lines += ["## Stage timeline", "", "| # | stage | event | detail |", "| --- | --- | --- | --- |"]
        for event in self.events:
            detail = {
                key: value
                for key, value in event.items()
                if key not in {"seq", "ts", "run_id", "stage", "event"}
            }
            lines.append(
                f"| {event['seq']} | {event['stage']} | {event['event']} | "
                f"{_short_json(detail)} |"
            )
        return "\n".join(lines) + "\n"


def _short_json(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str) if value else ""
    text = text.replace("|", "\\|")
    return text if len(text) <= 180 else text[:177] + "..."


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)
