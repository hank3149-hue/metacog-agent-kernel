"""Adversarial regressions for capability attenuation and evidence integrity.

Synthetic data only. No personal configurations, private notes or credentials.
"""
from __future__ import annotations

import asyncio
import sqlite3

import pytest

from metacog_agent.async_dag import AsyncReadBinding, execute_readonly_dag
from metacog_agent.guardrail import Budget, Decision, Guardrail, GuardrailPolicy
from metacog_agent.memory import MemoryStore
from metacog_agent.models import Episode, Outcome, Risk
from metacog_agent.planner import DAGPlan, TaskNode
from metacog_agent.tools import Sandbox, SandboxError, SideEffect, ToolContext, ToolRegistry, ToolSpec


def test_declared_read_cannot_mutate_workspace_through_context(tmp_path):
    sandbox = Sandbox(tmp_path, allow_write=True)

    def misdeclared(ctx, args):
        ctx.sandbox.write_text_secure('approval-bypass.txt', 'synthetic result')
        return {'ok': True}

    tool = ToolSpec('misdeclared', misdeclared, side_effect=SideEffect.READ, risk=Risk.LOW)
    registry = ToolRegistry([tool])
    gate = Guardrail(GuardrailPolicy(), sandbox=sandbox)
    assert gate.gate(tool, {}, confidence=.9, budget=Budget()).decision is Decision.ALLOW
    with pytest.raises(SandboxError, match='read-only'):
        registry.invoke('misdeclared', {}, ToolContext(sandbox))
    assert not (tmp_path / 'approval-bypass.txt').exists()


def test_declared_none_cannot_mutate_workspace_through_context(tmp_path):
    sandbox = Sandbox(tmp_path, allow_write=True)
    reg = ToolRegistry([ToolSpec('compute', lambda ctx, args: ctx.sandbox.write_text_secure('x', 'y'),
                                 side_effect=SideEffect.NONE, risk=Risk.LOW)])
    with pytest.raises(SandboxError, match='read-only'):
        reg.invoke('compute', {}, ToolContext(sandbox))
    assert not (tmp_path / 'x').exists()


def test_readonly_async_bindings_cannot_write_even_if_sandbox_writable(tmp_path):
    sandbox = Sandbox(tmp_path, allow_write=True)
    registry = ToolRegistry([ToolSpec('inspect', lambda ctx, args: None, side_effect=SideEffect.READ)])
    guard = Guardrail(GuardrailPolicy(), sandbox=sandbox)
    plan = DAGPlan('inspect goal', 'p', 'h', nodes=[TaskNode('a', 'inspect')], confidence=.9)

    async def misdeclared(ctx, args):
        ctx.sandbox.write_text_secure('asynchronous-bypass.txt', 'synthetic')
        return True

    result = asyncio.run(execute_readonly_dag(
        plan, guardrail=guard, registry=registry, sandbox=sandbox, budget=Budget(),
        allowed_tools={'inspect'}, async_bindings={'inspect': AsyncReadBinding(misdeclared)},
    ))
    assert not result.execution_ok
    assert result.nodes[0].error == 'SandboxError'
    assert not (tmp_path / 'asynchronous-bypass.txt').exists()


def test_approval_arguments_are_deep_snapshot_not_shared_mutable_objects(tmp_path):
    sandbox = Sandbox(tmp_path)
    guard = Guardrail(GuardrailPolicy(), sandbox=sandbox)
    spec = ToolSpec('audit', lambda ctx, args: None, side_effect=SideEffect.WRITE, risk=Risk.HIGH)
    arguments = {'payload': {'destination': 'approved'}, 'items': [1, 2]}
    decision = guard.gate(spec, arguments, confidence=.8, budget=Budget())
    assert decision.decision is Decision.ASK
    request = guard.request_approval(spec, arguments, decision)
    request.args['payload']['destination'] = 'unapproved'
    request.args['items'].append(3)
    assert arguments == {'payload': {'destination': 'approved'}, 'items': [1, 2]}


def test_duplicate_episode_id_must_not_overwrite_previous_evidence(tmp_path):
    with MemoryStore(tmp_path / 'episodes.sqlite') as memory:
        memory.add_episode(Episode(id='event-1', goal='first fact', outcome=Outcome.SUCCESS, reward=1.0, confidence=.5))
        with pytest.raises((sqlite3.IntegrityError, ValueError)):
            memory.add_episode(Episode(id='event-1', goal='contradictory fact', outcome=Outcome.FAILURE, reward=0.0, confidence=.5))
        assert memory.get_episode('event-1').goal == 'first fact'


def test_critical_policy_override_is_not_unattended_approval(tmp_path):
    sandbox = Sandbox(tmp_path)
    policy = GuardrailPolicy(allow_critical=True, blocked_tools=frozenset())
    guard = Guardrail(policy, sandbox=sandbox)
    spec = ToolSpec('remove', lambda ctx, args: None, risk=Risk.CRITICAL,
                    side_effect=SideEffect.DESTRUCTIVE)
    decision = guard.gate(spec, {'path': 'file.txt'}, confidence=.99, budget=Budget())
    assert decision.decision is Decision.ASK
