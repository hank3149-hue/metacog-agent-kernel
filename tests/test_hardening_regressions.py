"""Regression cases derived from executable counterexamples found in v0.2.0."""

import asyncio
import math

import pytest

from metacog_agent import Guardrail, GuardrailPolicy, KernelConfig, MetacogKernel, Sandbox
from metacog_agent.async_dag import AsyncDAGExecutor, NodeDenied, PreparedNode
from metacog_agent.guardrail import Budget, Decision
from metacog_agent.models import Risk
from metacog_agent.planner import DAGPlan, TaskNode
from metacog_agent.tools import SideEffect, ToolSpec


@pytest.mark.parametrize("confidence", [float("nan"), float("inf"), -float("inf"), -0.1, 1.1, True, "0.9"])
def test_guardrail_rejects_invalid_confidence_without_invoking_tool(confidence):
    spec = ToolSpec("read", lambda *_: pytest.fail("tool was run"),
                    side_effect=SideEffect.READ, risk=Risk.LOW)
    decision = Guardrail().gate(spec, {}, confidence=confidence, budget=Budget())
    assert decision.decision is Decision.DENY
    assert "confidence" in decision.reasons[0]
    assert math.isfinite(decision.confidence)


def test_guardrail_accepts_both_confidence_boundaries():
    spec = ToolSpec("read", lambda *_: None, side_effect=SideEffect.READ, risk=Risk.LOW)
    guardrail = Guardrail(GuardrailPolicy(hard_min_confidence=0, min_confidence=0))
    for value in (0.0, 1.0):
        assert guardrail.gate(spec, {}, confidence=value, budget=Budget()).decision is Decision.ALLOW


class _SingleReadPlanner:
    def propose(self, _observation):
        return [DAGPlan("inspect", "one-read", "one read permitted", nodes=[
            TaskNode("read", "list_dir", {"path": "."})],
            success_criteria=[{"kind": "node_ok", "node": "read"}], confidence=0.9)]


def test_kernel_runs_exactly_one_allowed_step(tmp_path):
    sandbox = Sandbox(tmp_path)
    kernel = MetacogKernel(
        sandbox=sandbox, planner=_SingleReadPlanner(),
        guardrail=Guardrail(GuardrailPolicy(max_steps=1), sandbox=sandbox),
        config=KernelConfig(max_attempts=1),
    )
    result = kernel.run("inspect")
    assert result.ok
    assert len(result.actions) == 1 and result.actions[0].ok
    assert result.budget.steps == result.budget.tool_calls == 1


def test_denial_aborts_all_prepared_parallel_siblings():
    async def scenario():
        invoked = []

        def prepare(node, deps):
            if node.id == "second":
                raise NodeDenied("operator denied")
            async def read():
                invoked.append(node.id)
                return node.id
            return PreparedNode(read, 1)

        plan = DAGPlan("goal", "branch", "read", nodes=[
            TaskNode("first", "read"), TaskNode("second", "read"),
            TaskNode("third", "read", depends_on=["first"]),
        ])
        result = await AsyncDAGExecutor().execute(plan, prepare=prepare, parallel_tools={"read"},
                                                  cancel_prepared_on_denial=True)
        assert invoked == []
        assert [r.state for r in result.nodes] == ["skipped", "denied", "skipped"]
        assert not result.execution_ok

    asyncio.run(scenario())


def test_bitemporal_strict_mode_rejects_implicit_recording_times():
    from datetime import datetime, timedelta, timezone
    from metacog_agent.causal import CausalEdge, TemporalCausalGraph, TemporalEvent

    before = datetime(2026, 1, 1, tzinfo=timezone.utc)
    after = before + timedelta(days=1)
    with TemporalCausalGraph(require_recorded_at=True) as graph:
        with pytest.raises(ValueError, match="recorded_at"):
            graph.add_event(TemporalEvent("a", "e", "k", before, "fixture"))
        for key in ("a", "b"):
            graph.add_event(TemporalEvent(key, "e", "k", before, "fixture", after))
        with pytest.raises(ValueError, match="recorded_at"):
            graph.add_edge(CausalEdge("ab", "a", "b", .7, before, "fixture"))
        graph.add_edge(CausalEdge("ab", "a", "b", .7, before, "fixture", recorded_at=after))
        assert graph.event("a", as_of=before) is None
        assert graph.outgoing("a", as_of=before) == []
        assert len(graph.outgoing("a", as_of=after)) == 1


def test_mcp_sdk_snake_case_contract_and_conflicting_flags(tmp_path):
    from types import SimpleNamespace
    from metacog_agent.mcp_bridge import MCPReadBridge, MCPBridgeError, MCPReadTool
    from metacog_agent.tools import ToolContext

    input_schema = {"type": "object", "properties": {}, "additionalProperties": False}
    output_schema = {"type": "object", "properties": {"value": {"type": "integer"}},
                     "required": ["value"], "additionalProperties": False}

    class Session:
        def __init__(self):
            self.reply = SimpleNamespace(is_error=False, structured_content={"value": 4})
        async def call_tool(self, _name, _args):
            return self.reply

    async def scenario():
        session = Session()
        bridge = MCPReadBridge(session, allowlist={"query": MCPReadTool("remote", input_schema, output_schema)})
        ctx = ToolContext(Sandbox(tmp_path, allow_network=True))
        assert await bridge.read("query", {}, context=ctx) == {"value": 4}
        session.reply = SimpleNamespace(isError=False, is_error=True, structuredContent={"value": 4})
        with pytest.raises(MCPBridgeError, match="invalid envelope"):
            await bridge.read("query", {}, context=ctx)
        session.reply = SimpleNamespace(is_error=False, structured_content={"value": "wrong"})
        with pytest.raises(MCPBridgeError, match="output fails"):
            await bridge.read("query", {}, context=ctx)

    asyncio.run(scenario())


@pytest.mark.parametrize("kwargs", [
    {"allow_critical": "False"},
    {"dry_run": "False"},
    {"min_confidence": float("nan")},
    {"hard_min_confidence": float("-inf")},
    {"min_confidence": 1.3},
    {"max_seconds": float("nan")},
    {"max_seconds": float("inf")},
    {"max_steps": float("nan")},
    {"max_tool_calls": True},
    {"max_tokens": -5},
    {"max_consecutive_failures": 0},
    {"blocked_tools": "remove_path"},
])
def test_policy_rejects_invalid_limits_and_boolean_strings(kwargs):
    with pytest.raises(ValueError):
        GuardrailPolicy(**kwargs)


@pytest.mark.parametrize("kwargs", [
    {"max_seconds": float("nan")},
    {"max_seconds": float("inf")},
    {"max_steps": float("nan")},
    {"max_tokens": True},
    {"tool_calls": -1},
    {"started": float("nan")},
])
def test_budget_rejects_invalid_counters_and_unbounded_clock(kwargs):
    with pytest.raises(ValueError):
        Budget(**kwargs)


def test_zero_budget_remains_a_valid_explicit_denial():
    assert Budget(max_steps=0).stop_reason() is not None
    assert GuardrailPolicy(max_steps=0).max_steps == 0
