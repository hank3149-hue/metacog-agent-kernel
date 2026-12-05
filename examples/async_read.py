"""Bounded parallel local reads; only executes the explicitly allowed tool."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from metacog_agent import DAGPlan, Guardrail, GuardrailPolicy, Sandbox, TaskNode, default_registry
from metacog_agent.async_dag import execute_readonly_dag
from metacog_agent.guardrail import Budget

async def main():
    with TemporaryDirectory() as d:
        for name in ("a", "b"):
            Path(d, name + ".txt").write_text(name, encoding="utf-8")
        sandbox = Sandbox(d, allow_write=False)
        rules = GuardrailPolicy()
        plan = DAGPlan("inspect demo files", "demo", "read two files independently", confidence=0.9,
            nodes=[TaskNode(k, "read_text", {"path": k + ".txt"}) for k in ("a", "b")])
        result = await execute_readonly_dag(plan, guardrail=Guardrail(rules, sandbox=sandbox),
            registry=default_registry(), sandbox=sandbox, budget=Budget(), allowed_tools={"read_text"},
            parallel_tools={"read_text"})
        assert result.execution_ok
        print({k: value["text"] for k, value in result.outputs.items()})

if __name__ == "__main__":
    asyncio.run(main())
