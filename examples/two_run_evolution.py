"""Two runs, one memory: watch the kernel get better at the same goal.

    python examples/two_run_evolution.py

The first run has to recover from a stale path in the goal. The second run
recalls the lesson, plans the discovery step up front, and succeeds on attempt 1.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from metacog_agent import Guardrail, GuardrailPolicy, KernelConfig, MemoryStore, Sandbox
from metacog_agent.guardrail import approve_all
from metacog_agent.kernel import MetacogKernel


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="metacog-demo-"))
    (root / "data").mkdir()
    (root / "data" / "sales_2024.txt").write_text("Jan 120\nFeb 90\nMar 210\n", encoding="utf-8")
    memory = MemoryStore(":memory:")

    def run(goal: str):
        sandbox = Sandbox(root)
        kernel = MetacogKernel(
            sandbox=sandbox,
            memory=memory,
            guardrail=Guardrail(GuardrailPolicy(), sandbox=sandbox, approver=approve_all),
            config=KernelConfig(max_attempts=2),
        )
        return kernel.run(goal)

    goal = "Summarize the sales numbers in data/sales.csv"
    cold = run(goal)
    warm = run(goal)

    for label, result in (("cold", cold), ("warm", warm)):
        print(
            f"{label}: plan={result.plan.name:<16} attempts={result.attempts} "
            f"confidence={result.confidence:.2f} steps={len(result.actions)} "
            f"lessons={len(result.lessons)}"
        )

    print("\nlearned:")
    for lesson in memory.lessons():
        print(f"  [{lesson.kind}] {lesson.key}  weight={lesson.weight:.2f}")
    print(f"\nwrote: {(root / 'summary.md').read_text(encoding='utf-8').strip()}")
    memory.close()


if __name__ == "__main__":
    main()
