import asyncio

import pytest

from metacog_agent.async_dag import AsyncDAGExecutor, AsyncReadBinding, PreparedNode, execute_readonly_dag
from metacog_agent.guardrail import Budget, Guardrail, GuardrailPolicy
from metacog_agent.models import Risk
from metacog_agent.planner import DAGPlan, PlanError, TaskNode
from metacog_agent.tools import Sandbox, SideEffect, ToolRegistry, ToolSpec


def dag(*nodes, confidence=0.9):
    return DAGPlan("goal", "plan", "hypothesis", nodes=list(nodes), confidence=confidence)


def test_read_nodes_overlap_and_barrier_stays_serial():
    async def main():
        active = set()
        peak = 0
        groups = []

        def prepare(node, deps):
            async def run():
                nonlocal peak
                if node.tool == "effect":
                    assert not active
                    groups.append("barrier")
                else:
                    assert node.id != "c" or "barrier" in groups
                    active.add(node.id)
                    peak = max(peak, len(active))
                    await asyncio.sleep(0.01)
                    active.remove(node.id)
                return node.id
            return PreparedNode(run, 1)

        plan = dag(TaskNode("a", "read"), TaskNode("b", "read"), TaskNode("w", "effect"), TaskNode("c", "read"))
        result = await AsyncDAGExecutor(max_concurrency=2).execute(plan, prepare=prepare, parallel_tools={"read"})
        assert peak == 2
        assert list(result.outputs) == ["a", "b", "w", "c"]
        assert result.execution_ok

    asyncio.run(main())


def test_default_never_overlaps():
    async def main():
        running = False

        def prepare(node, deps):
            async def run():
                nonlocal running
                assert not running
                running = True
                await asyncio.sleep(0.01)
                running = False
                return node.id
            return PreparedNode(run, 1)

        result = await AsyncDAGExecutor().execute(dag(TaskNode("a", "read"), TaskNode("b", "read")), prepare=prepare)
        assert result.execution_ok

    asyncio.run(main())


def test_dependencies_and_no_sibling_scope():
    async def main():
        seen = {}

        def prepare(n, deps):
            seen[n.id] = deps
            async def run():
                return n.id
            return PreparedNode(run, 1)

        nodes = TaskNode("a", "read"), TaskNode("b", "read"), TaskNode("c", "read", depends_on=["a"])
        result = await AsyncDAGExecutor().execute(dag(*nodes), prepare=prepare, parallel_tools={"read"})
        assert result.execution_ok
        assert seen == {"a": {}, "b": {}, "c": {"a": "a"}}

    asyncio.run(main())


@pytest.mark.parametrize("nodes", [
    (),
    (TaskNode("a", "read", depends_on=["b"]),),
    (TaskNode("a", "read", depends_on=["a"]),),
    (TaskNode("a", "read"), TaskNode("a", "read")),
])
def test_invalid_graph_has_no_side_effects(nodes):
    def prepare(node, deps):
        pytest.fail("validation ran too late")

    with pytest.raises(PlanError):
        asyncio.run(AsyncDAGExecutor().execute(dag(*nodes), prepare=prepare))


def test_independent_branch_continues_after_failure():
    async def main():
        def prepare(n, deps):
            async def run():
                if n.id == "a":
                    raise RuntimeError("do not leak this")
                return n.id
            return PreparedNode(run, 1)
        nodes = TaskNode("a", "read"), TaskNode("b", "read"), TaskNode("c", "read", depends_on=["a"])
        result = await AsyncDAGExecutor().execute(dag(*nodes), prepare=prepare, parallel_tools={"read"})
        assert [n.state for n in result.nodes] == ["failed", "ok", "skipped"]
        assert result.nodes[0].error == "RuntimeError"
    asyncio.run(main())


def test_timeout_cancels_coroutine():
    async def main():
        cancelled = False

        async def run():
            nonlocal cancelled
            try:
                await asyncio.sleep(2)
            finally:
                cancelled = True
        result = await AsyncDAGExecutor().execute(dag(TaskNode("a", "read")), prepare=lambda *xs: PreparedNode(run, .01))
        assert result.nodes[0].error == "node timed out"
        assert cancelled
    asyncio.run(main())


def test_cancelling_executor_cancels_native_async_children():
    async def main():
        started = asyncio.Event()
        cancelled = set()
        active = set()

        def prepare(n, deps):
            async def run():
                active.add(n.id)
                if len(active) == 2:
                    started.set()
                try:
                    await asyncio.sleep(30)
                finally:
                    cancelled.add(n.id)
            return PreparedNode(run, 10)
        execution = asyncio.create_task(
            AsyncDAGExecutor().execute(dag(TaskNode("a", "read"), TaskNode("b", "read")),
                                       prepare=prepare, parallel_tools={"read"}))
        await asyncio.wait_for(started.wait(), 1)
        execution.cancel()
        with pytest.raises(asyncio.CancelledError):
            await execution
        assert cancelled == {"a", "b"}

    asyncio.run(main())


@pytest.mark.parametrize("effect", [SideEffect.WRITE, SideEffect.EXTERNAL, SideEffect.DESTRUCTIVE])
def test_readonly_executor_refuses_effect_even_if_allowlisted(tmp_path, effect):
    sandbox = Sandbox(tmp_path)
    registry = ToolRegistry([ToolSpec("mutate", lambda *_: pytest.fail("ran"), side_effect=effect)])
    result = asyncio.run(execute_readonly_dag(
        dag(TaskNode("a", "mutate")), guardrail=Guardrail(sandbox=sandbox), registry=registry, sandbox=sandbox,
        budget=Budget(), allowed_tools={"mutate"}, parallel_tools={"mutate"},
    ))
    assert result.nodes[0].state == "denied"


def test_readonly_executor_reserves_budget_before_launch(tmp_path):
    sandbox = Sandbox(tmp_path)
    registry = ToolRegistry([ToolSpec("read", lambda *_: "ok")])
    budget = Budget(max_tool_calls=1)
    result = asyncio.run(execute_readonly_dag(
        dag(TaskNode("a", "read"), TaskNode("b", "read")), guardrail=Guardrail(sandbox=sandbox),
        registry=registry, sandbox=sandbox, budget=budget, allowed_tools={"read"}, parallel_tools={"read"},
    ))
    assert [n.state for n in result.nodes] == ["ok", "denied"]
    assert (budget.steps, budget.tool_calls) == (1, 1)


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), -1, 2])
def test_readonly_executor_checks_confidence(tmp_path, invalid):
    sandbox = Sandbox(tmp_path)
    with pytest.raises(ValueError, match="confidence"):
        asyncio.run(execute_readonly_dag(
            dag(TaskNode("a", "read"), confidence=invalid), guardrail=Guardrail(sandbox=sandbox),
            registry=ToolRegistry(), sandbox=sandbox, budget=Budget(), allowed_tools={"read"},
        ))


def test_readonly_executor_does_not_use_approval_callback(tmp_path):
    sandbox = Sandbox(tmp_path)
    registry = ToolRegistry([ToolSpec("read", lambda *_: pytest.fail("ran"), risk=Risk.HIGH)])
    guard = Guardrail(GuardrailPolicy(), sandbox=sandbox, approver=lambda *_: pytest.fail("asked"))
    result = asyncio.run(execute_readonly_dag(
        dag(TaskNode("a", "read")), guardrail=guard, registry=registry, sandbox=sandbox,
        budget=Budget(), allowed_tools={"read"},
    ))
    assert result.nodes[0].state == "denied"


def test_async_read_binding_and_placeholder(tmp_path):
    sandbox = Sandbox(tmp_path)
    registry = ToolRegistry([ToolSpec("read", lambda *_: pytest.fail("sync fallback"))])

    async def read(ctx, args):
        assert ctx.sandbox.root == sandbox.root
        assert ctx.sandbox.allow_write is False
        return {"value": args["value"]}

    nodes = (TaskNode("a", "read", args={"value": 3}),
             TaskNode("b", "read", args={"value": "{{a.value}}"}, depends_on=["a"]))
    result = asyncio.run(execute_readonly_dag(
        dag(*nodes), guardrail=Guardrail(sandbox=sandbox), registry=registry,
        sandbox=sandbox, budget=Budget(), allowed_tools={"read"}, async_bindings={"read": AsyncReadBinding(read)},
    ))
    assert result.outputs["b"]["value"] == 3
