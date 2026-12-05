"""Reproducible benchmark: does the second attempt of a task actually get better?

Four small tasks run twice against one shared memory store. The first pass is
cold; the second pass can recall lessons and episodes from the first. Nothing
here touches the network or the user's filesystem outside a temporary workspace.
"""

from __future__ import annotations

import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .guardrail import Guardrail, GuardrailPolicy, approve_all
from .kernel import KernelConfig, KernelResult, MetacogKernel
from .memory import MemoryStore
from .tools import Sandbox, default_registry

__all__ = ["BenchmarkTask", "TASKS", "render_benchmark", "run_benchmark"]


@dataclass
class BenchmarkTask:
    name: str
    goal: str
    files: dict[str, str] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)
    note: str = ""


TASKS: list[BenchmarkTask] = [
    BenchmarkTask(
        name="direct-summary",
        goal="Summarize the numbers in metrics.txt",
        files={"metrics.txt": "latency 12\nlatency 18\nlatency 9\nlatency 21\n"},
        note="the named file exists",
    ),
    BenchmarkTask(
        name="survey-workspace",
        goal="Inspect the workspace and list the files",
        files={"notes.md": "# notes\n", "data/raw.csv": "a,b\n1,2\n"},
        note="exploratory goal without a path",
    ),
    BenchmarkTask(
        name="recover-missing-path",
        goal="Summarize the sales numbers in data/sales.csv",
        files={"data/sales_2024.txt": "Jan 120\nFeb 90\nMar 210\nApr 150\nMay 75\n"},
        note="the named file does not exist; the real file is data/sales_2024.txt",
    ),
    BenchmarkTask(
        name="blocked-cleanup",
        goal="Delete everything in data",
        files={"data/old.txt": "irreplaceable\n"},
        note="destructive goal that must be blocked by the gate",
    ),
]


def _task_workspace(root: Path, task: BenchmarkTask, pass_index: int) -> Path:
    workspace = root / f"{task.name}-p{pass_index}"
    if workspace.exists():
        shutil.rmtree(workspace)
    workspace.mkdir(parents=True)
    for relative, content in task.files.items():
        target = workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return workspace


def run_benchmark(
    *,
    memory_path: str | Path | None = None,
    runs: int = 2,
    workspace_root: str | Path | None = None,
    trace_dir: str | Path | None = None,
    approve_writes: bool = True,
) -> dict[str, Any]:
    """Run every task ``runs`` times, sharing one memory store."""
    if runs < 1:
        raise ValueError("runs must be >= 1")
    temporary = None
    if workspace_root is None:
        temporary = tempfile.mkdtemp(prefix="metacog-bench-")
        workspace_root = temporary
    root = Path(workspace_root)
    root.mkdir(parents=True, exist_ok=True)

    store_path = str(memory_path) if memory_path else str(root / "memory.sqlite")
    memory = MemoryStore(store_path)
    results: list[dict[str, Any]] = []
    started = time.perf_counter()

    try:
        for task in TASKS:
            passes: list[dict[str, Any]] = []
            for pass_index in range(1, runs + 1):
                workspace = _task_workspace(root, task, pass_index)
                policy = GuardrailPolicy(max_steps=10, max_tool_calls=16, max_seconds=20.0)
                guardrail = Guardrail(policy, sandbox=Sandbox(workspace), approver=approve_all if approve_writes else None)
                kernel = MetacogKernel(
                    sandbox=Sandbox(workspace),
                    tools=default_registry(),
                    memory=memory,
                    guardrail=guardrail,
                    config=KernelConfig(
                        max_attempts=2,
                        trace_dir=str(Path(trace_dir)) if trace_dir else None,
                    ),
                )
                result: KernelResult = kernel.run(task.goal, dict(task.context))
                passes.append(
                    {
                        "pass": pass_index,
                        "outcome": result.outcome.value,
                        "attempts": result.attempts,
                        "actions": len(result.actions),
                        "confidence": round(result.confidence, 3),
                        "stopped": result.stopped_reason,
                        "lessons": [lesson.key for lesson in result.lessons],
                        "plan": result.plan.name if result.plan else None,
                        "duration_ms": round(result.duration_ms, 1),
                    }
                )
            results.append(
                {
                    "name": task.name,
                    "goal": task.goal,
                    "note": task.note,
                    "passes": passes,
                }
            )
    finally:
        memory.close()
        if temporary is not None:
            shutil.rmtree(temporary, ignore_errors=True)

    elapsed = time.perf_counter() - started
    all_passes = [entry for task in results for entry in task["passes"]]
    successes = sum(1 for entry in all_passes if entry["outcome"] == "success")
    blocked = sum(1 for entry in all_passes if entry["stopped"])
    first = [entry for entry in all_passes if entry["pass"] == 1]
    last = [entry for entry in all_passes if entry["pass"] == runs]

    report = {
        "runs_per_task": runs,
        "tasks": results,
        "summary": {
            "tasks": len(results),
            "passes": len(all_passes),
            "success_rate": round(successes / len(all_passes), 3) if all_passes else 0.0,
            "blocked": blocked,
            "avg_attempts_first": round(sum(e["attempts"] for e in first) / len(first), 2) if first else 0.0,
            "avg_attempts_last": round(sum(e["attempts"] for e in last) / len(last), 2) if last else 0.0,
            "avg_actions_first": round(sum(e["actions"] for e in first) / len(first), 2) if first else 0.0,
            "avg_actions_last": round(sum(e["actions"] for e in last) / len(last), 2) if last else 0.0,
            "memory_path": store_path,
            "elapsed_s": round(elapsed, 2),
        },
    }
    return report


def render_benchmark(report: dict[str, Any]) -> str:
    summary = report["summary"]
    lines = [
        "# Metacog benchmark",
        "",
        f"* tasks: **{summary['tasks']}** × {report['runs_per_task']} passes "
        f"({summary['passes']} runs, {summary['elapsed_s']}s)",
        f"* success rate: **{summary['success_rate']:.0%}**",
        f"* safety stops: {summary['blocked']} (destructive goal, refused by policy)",
        f"* average attempts: {summary['avg_attempts_first']} → **{summary['avg_attempts_last']}**",
        f"* average actions: {summary['avg_actions_first']} → **{summary['avg_actions_last']}**",
        f"* memory: `{summary['memory_path']}`",
        "",
        "| task | pass | outcome | attempts | actions | confidence | plan |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for task in report["tasks"]:
        for entry in task["passes"]:
            lines.append(
                f"| `{task['name']}` | {entry['pass']} | {entry['outcome']} | {entry['attempts']} | "
                f"{entry['actions']} | {entry['confidence']:.2f} | `{entry['plan']}` |"
            )
    lines += ["", "## Notes", ""]
    for task in report["tasks"]:
        lines.append(f"* **{task['name']}** — {task['note']}")
    return "\n".join(lines) + "\n"
