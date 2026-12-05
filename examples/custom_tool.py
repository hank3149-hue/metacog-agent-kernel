"""Adding a tool: declare its risk, implement it, and give it a rollback hook.

    python examples/custom_tool.py

Tools receive a ``ToolContext`` (sandbox + dry-run flag) and a dict of arguments.
Anything they return becomes available to later nodes as ``{{node_id.field}}``.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from metacog_agent import Guardrail, GuardrailPolicy, MemoryStore, Sandbox, ToolContext
from metacog_agent.guardrail import approve_all
from metacog_agent.kernel import KernelConfig, MetacogKernel
from metacog_agent.models import Risk
from metacog_agent.tools import SideEffect, ToolRegistry, ToolSpec, default_registry


def tally(ctx: ToolContext, args: dict) -> dict:
    """Append a line to a running tally file inside the sandbox."""
    path = ctx.resolve(args.get("path", "tally.csv"))
    entry = str(args.get("entry", ""))
    previous = path.read_text(encoding="utf-8") if path.exists() else ""
    ctx.extra.setdefault("_tally_previous", {})[str(path)] = previous
    if not ctx.dry_run:
        path.write_text(previous + entry + "\n", encoding="utf-8")
    return {"path": ctx.rel(path), "lines": len(previous.splitlines()) + 1, "dry_run": ctx.dry_run}


def undo_tally(ctx: ToolContext, args: dict, result: object) -> None:
    path = ctx.resolve(args.get("path", "tally.csv"))
    previous = ctx.extra.get("_tally_previous", {}).get(str(path), "")
    path.write_text(previous, encoding="utf-8")


def registry_with_tally() -> ToolRegistry:
    registry = default_registry()
    registry.add(
        ToolSpec(
            name="tally_append",
            fn=tally,
            description="Append one line to a tally file.",
            side_effect=SideEffect.WRITE,
            risk=Risk.MEDIUM,
            rollback=undo_tally,
        )
    )
    return registry


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="metacog-tool-"))
    sandbox = Sandbox(root)
    memory = MemoryStore(":memory:")
    kernel = MetacogKernel(
        sandbox=sandbox,
        tools=registry_with_tally(),
        memory=memory,
        guardrail=Guardrail(GuardrailPolicy(), sandbox=sandbox, approver=approve_all),
        config=KernelConfig(max_attempts=1),
    )

    # A hand-written plan is fine too: the kernel gates and traces any DAGPlan.
    from metacog_agent.planner import DAGPlan, TaskNode

    plan = DAGPlan(
        goal="record two measurements",
        name="manual",
        hypothesis="append both measurements and verify the file exists",
        nodes=[
            TaskNode("first", "tally_append", {"path": "tally.csv", "entry": "latency,12"}),
            TaskNode(
                "second",
                "tally_append",
                {"path": "tally.csv", "entry": "latency,18"},
                depends_on=["first"],
            ),
        ],
        success_criteria=[{"kind": "file_exists", "target": "tally.csv"}],
        confidence=0.8,
        risk=0.45,
    )
    kernel.planner = type("Fixed", (), {"propose": lambda self, obs: [plan], "replan": lambda self, *a: []})()
    result = kernel.run(plan.goal)
    print(result.summary())
    print("\ntally.csv:\n" + (root / "tally.csv").read_text(encoding="utf-8"))
    memory.close()


if __name__ == "__main__":
    main()
