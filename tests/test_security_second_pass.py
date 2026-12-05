"""Adversarial tests based on independently reproduced v0.2.0-hardening flaws."""
import os
from dataclasses import FrozenInstanceError

import pytest

from metacog_agent.guardrail import Budget, Guardrail, GuardrailPolicy, Decision
from metacog_agent.models import Risk
from metacog_agent.planner import DAGPlan, HeuristicCritic
from metacog_agent.tools import (
    Sandbox, SandboxError, ToolContext, ToolError, ToolRegistry, ToolSpec,
    ToolTimeout, SideEffect, default_registry,
)


def fixtures(tmp_path):
    safe = tmp_path / 'safe'
    safe.mkdir()
    secret = tmp_path / 'external.txt'
    secret.write_text('credential_canary_12345', encoding='utf-8')
    (safe / 'shortcut.txt').symlink_to(secret)
    return safe, secret, ToolContext(Sandbox(safe))


def test_grep_does_not_read_symlink_to_outside(tmp_path):
    _, secret, ctx = fixtures(tmp_path)
    result = default_registry().invoke('grep', {'pattern': 'credential_canary', 'path': '.'}, ctx)
    assert result['matches'] == []
    assert secret.read_text(encoding='utf-8') == 'credential_canary_12345'


def test_read_text_rejects_outside_link(tmp_path):
    _, _, ctx = fixtures(tmp_path)
    with pytest.raises(SandboxError):
        default_registry().invoke('read_text', {'path': 'shortcut.txt'}, ctx)


def test_list_dir_does_not_stat_external_symlink(tmp_path):
    _, _, ctx = fixtures(tmp_path)
    result = default_registry().invoke('list_dir', {'path': '.'}, ctx)
    assert result['entries'] == [{'name': 'shortcut.txt', 'type': 'link', 'size': None}]


def test_list_files_does_not_expose_external_link(tmp_path):
    _, _, ctx = fixtures(tmp_path)
    result = default_registry().invoke('list_files', {'pattern': 'shortcut*'}, ctx)
    assert result['matches'] == []


def test_critic_refuses_escaped_file_exists(tmp_path):
    _, _, ctx = fixtures(tmp_path)
    plan = DAGPlan('goal', 'name', 'claim', success_criteria=[{'kind':'file_exists','target':'shortcut.txt'}])
    result = HeuristicCritic().verify(plan, [], ctx.sandbox)
    assert not result.ok and result.score == 0


def test_empty_criteria_do_not_certify_success(tmp_path):
    plan = DAGPlan('goal', 'name', 'claim', success_criteria=[])
    result = HeuristicCritic().verify(plan, [], Sandbox(tmp_path))
    assert not result.ok and result.score == 0
    assert any('no success criteria' in reason for reason in result.reasons)


def test_guardrail_policy_is_immutable_after_validation():
    policy = GuardrailPolicy(blocked_tools={'remove_path'})
    assert type(policy.blocked_tools) is frozenset
    with pytest.raises(FrozenInstanceError):
        policy.allow_critical = 'False'
    with pytest.raises(AttributeError):
        policy.blocked_tools.add('read_text')
    guard = Guardrail(policy)
    blocked = guard.gate(ToolSpec('remove_path', lambda *_:None, risk=Risk.CRITICAL), {},
                         confidence=.9, budget=Budget())
    assert blocked.decision is Decision.DENY


def test_grep_hides_dot_directories(tmp_path):
    (tmp_path / '.secrets').mkdir()
    (tmp_path / '.secrets' / 'hidden.txt').write_text('private_canary')
    result = default_registry().invoke('grep', {'pattern': 'private_canary', 'path': '.'}, ToolContext(Sandbox(tmp_path)))
    assert result['matches'] == []


@pytest.mark.parametrize('limit', [0, -1, 501, 0.5, True])
def test_grep_rejects_invalid_match_limits(tmp_path, limit):
    with pytest.raises(ToolError):
        default_registry().invoke('grep', {'pattern':'abc', 'max_matches':limit}, ToolContext(Sandbox(tmp_path)))


@pytest.mark.parametrize('timeout', [0, -2, float('nan'), float('inf'), True])
def test_registry_rejects_invalid_timeout_at_registration(timeout):
    with pytest.raises(ValueError):
        ToolRegistry([ToolSpec('blocked', lambda *_: pytest.fail('ran'), timeout_s=timeout)])


@pytest.mark.parametrize('timeout', [0, -2, float('nan'), float('inf'), True])
def test_registry_rejects_invalid_timeout_override_before_run(tmp_path, timeout):
    registry = ToolRegistry([ToolSpec('blocked', lambda *_: pytest.fail('ran'))])
    with pytest.raises(ToolTimeout):
        registry.invoke('blocked', {}, ToolContext(Sandbox(tmp_path)), timeout_s=timeout)


def test_regular_nested_reads_still_work(tmp_path):
    (tmp_path/'notes').mkdir()
    (tmp_path/'notes'/'a.txt').write_text('readable')
    result = default_registry().invoke('read_text', {'path':'notes/a.txt'}, ToolContext(Sandbox(tmp_path)))
    assert result['text'] == 'readable'


@pytest.mark.skipif(os.name != 'posix', reason='POSIX dirfd/no-follow guard')
def test_read_text_rejects_directory_swap_after_lexical_validation(tmp_path, monkeypatch):
    sandbox_root = tmp_path / 'workspace'
    sandbox_root.mkdir()
    parent = sandbox_root / 'data'
    parent.mkdir()
    (parent/'readme.txt').write_text('inside')
    outer = tmp_path / 'outside'
    outer.mkdir()
    (outer/'readme.txt').write_text('outside_canary')
    sandbox = Sandbox(sandbox_root)
    old_resolve = sandbox.resolve
    switched = False

    def race_resolve(path, *, must_exist=False):
        nonlocal switched
        target = old_resolve(path, must_exist=must_exist)
        if not switched:
            switched = True
            parent.rename(sandbox_root/'data_original')
            parent.symlink_to(outer, target_is_directory=True)
        return target

    monkeypatch.setattr(sandbox, 'resolve', race_resolve)
    with pytest.raises(SandboxError):
        sandbox.read_text_secure('data/readme.txt')
    assert (outer/'readme.txt').read_text() == 'outside_canary'


def test_max_read_bytes_and_chars_bounds(tmp_path):
    with pytest.raises(ValueError):
        Sandbox(tmp_path, max_read_bytes=-1)
    (tmp_path/'large.txt').write_text('X'*100)
    sb = Sandbox(tmp_path, max_read_bytes=10)
    with pytest.raises(SandboxError):
        sb.read_text_secure('large.txt')
    with pytest.raises(ToolError):
        Sandbox(tmp_path).read_text_secure('large.txt', max_chars=-1)


def test_atomic_write_failure_does_not_destroy_original(tmp_path, monkeypatch):
    import metacog_agent.tools as mod
    target = tmp_path / 'report.txt'
    target.write_text('before')
    sb = Sandbox(tmp_path)

    def fail_before_content(*_args, **_kwargs):
        raise OSError('simulated storage failure')

    monkeypatch.setattr(mod.os, 'write', fail_before_content)
    with pytest.raises((SandboxError, OSError)):
        sb.write_text_secure('report.txt', 'after')
    assert target.read_text() == 'before'
    assert not list(tmp_path.glob('.metacog-tmp-*'))


def test_rollback_does_not_overwrite_concurrent_edits(tmp_path):
    target = tmp_path / 'report.txt'
    target.write_text('before')
    ctx = ToolContext(Sandbox(tmp_path))
    registry = default_registry()
    result = registry.invoke('write_text', {'path':'report.txt','text':'after'}, ctx)
    target.write_text('third-party-change')
    with pytest.raises(ToolError, match='content changed'):
        registry.get('write_text').rollback(ctx, {'path':'report.txt'}, result)
    assert target.read_text() == 'third-party-change'


def test_rollback_restores_invalid_utf8_without_loss(tmp_path):
    target = tmp_path / 'report.bin'
    payload = b'original-\xfe'
    target.write_bytes(payload)
    ctx = ToolContext(Sandbox(tmp_path))
    registry = default_registry()
    result = registry.invoke('write_text', {'path':'report.bin','text':'replacement'}, ctx)
    registry.get('write_text').rollback(ctx, {'path':'report.bin'}, result)
    assert target.read_bytes() == payload


@pytest.mark.skipif(os.name != 'posix', reason='POSIX dirfd/no-follow guard')
def test_write_refuses_parent_directory_swap(tmp_path, monkeypatch):
    root = tmp_path/'workspace'
    root.mkdir()
    (root/'data').mkdir()
    (root/'data'/'report.txt').write_text('inside')
    outside = tmp_path/'outside'
    outside.mkdir()
    (outside/'report.txt').write_text('canary')
    sandbox = Sandbox(root)
    original = sandbox.resolve
    switched = False

    def race(path, *, must_exist=False):
        nonlocal switched
        resolved = original(path, must_exist=must_exist)
        if not switched:
            switched = True
            (root/'data').rename(root/'data_original')
            (root/'data').symlink_to(outside, target_is_directory=True)
        return resolved

    monkeypatch.setattr(sandbox, 'resolve', race)
    with pytest.raises(SandboxError):
        sandbox.write_text_secure('data/report.txt','should-not-leak')
    assert (outside/'report.txt').read_text() == 'canary'


def test_successful_write_is_complete_and_atomic(tmp_path):
    ctx = ToolContext(Sandbox(tmp_path))
    reg = default_registry()
    payload = '한글' * 50
    result = reg.invoke('write_text', {'path':'deep/new.txt','text':payload}, ctx)
    assert result['bytes'] == len(payload.encode('utf-8'))
    assert (tmp_path/'deep/new.txt').read_text() == payload
    assert not list(tmp_path.rglob('.metacog-tmp-*'))


def test_grep_rejects_truncated_scan(tmp_path):
    sandbox = Sandbox(tmp_path, max_read_bytes=1_100_000)
    (tmp_path/'giant.txt').write_text('x' * 1_000_002)
    with pytest.raises(ToolError, match='complete bounded'):
        default_registry().invoke('grep', {'pattern':'nothing','path':'.'}, ToolContext(sandbox))


@pytest.mark.parametrize('flag,value', [
    ('allow_write', 'False'), ('allow_network', 'False'),
    ('allow_write', 1), ('allow_network', None),
])
def test_sandbox_rejects_textual_or_numeric_permissions(tmp_path, flag, value):
    with pytest.raises(ValueError, match='booleans'):
        Sandbox(tmp_path, **{flag:value})


@pytest.mark.parametrize('kwargs', [
    {'allow_inference':'False'}, {'share_goal':'False'},
    {'allow_inference':1}, {'share_goal':None},
    {'allowed_paths':'foo'}, {'timeout_s':True},
])
def test_llm_policy_rejects_ambiguous_privacy_permissions(kwargs):
    from metacog_agent.llm_planner import LLMPolicy
    with pytest.raises(ValueError):
        LLMPolicy(**kwargs)


def test_llm_policy_approved_paths_are_immutable():
    from metacog_agent.llm_planner import LLMPolicy
    paths = ['one.txt']
    policy = LLMPolicy(allowed_paths=paths)
    paths.append('secret.txt')
    assert policy.allowed_paths == ('one.txt',)


@pytest.mark.parametrize('name,value', [
    ('max_seconds',float('nan')), ('max_seconds',float('inf')),
    ('max_tokens',float('nan')), ('max_tool_calls',-4),
    ('steps',-1), ('started',float('inf')),
])
def test_mutated_budget_fails_closed_at_gate(name,value):
    budget=Budget()
    setattr(budget,name,value)
    spec=ToolSpec('read',lambda *_:pytest.fail('unexpected execution'),
                  side_effect=SideEffect.READ,risk=Risk.LOW)
    result=Guardrail().gate(spec,{},confidence=.9,budget=budget)
    assert result.decision is Decision.DENY
    assert 'invalid budget state' in result.reasons[0]


@pytest.mark.parametrize('count', [-1,True,3.2,float('nan'),'5'])
def test_token_accounting_rejects_invalid_types(count):
    with pytest.raises(ValueError):
        Budget().spend_tokens(count)


@pytest.mark.parametrize('kwargs', [
    {'max_attempts':0},{'memory_k_episodes':-1},
    {'rollback_on_failure':'False'}, {'min_lesson_score':float('nan')},
])
def test_kernel_config_rejects_ambiguous_settings(kwargs):
    from metacog_agent.kernel import KernelConfig
    with pytest.raises(ValueError):
        KernelConfig(**kwargs)


@pytest.mark.parametrize('answer', ['False',1,[],None])
def test_approval_callback_requires_literal_true(tmp_path,answer):
    from metacog_agent import MetacogKernel
    from metacog_agent.kernel import KernelConfig
    from metacog_agent.planner import TaskNode

    class Planner:
        def propose(self,observation):
            return [DAGPlan(observation.goal,'one','test',nodes=[TaskNode('check','high_read')],
                            success_criteria=[{'kind':'node_ok','node':'check'}],confidence=.9)]

    sandbox=Sandbox(tmp_path)
    registry=ToolRegistry([ToolSpec('high_read',lambda *_:pytest.fail('was approved'),
                                    side_effect=SideEffect.READ,risk=Risk.HIGH)])
    kernel=MetacogKernel(sandbox=sandbox,tools=registry,planner=Planner(),
                         guardrail=Guardrail(sandbox=sandbox,approver=lambda _:answer),
                         config=KernelConfig(max_attempts=1))
    result=kernel.run('inspect test')
    assert not result.ok
    assert not (tmp_path/'any.txt').exists()


def test_mcp_start_requires_literal_boolean_true():
    import asyncio
    from metacog_agent.mcp_bridge import open_stdio_bridge, MCPBridgeError
    async def run():
        async with open_stdio_bridge(command='/bin/echo',allowlist={},allow_start='False'):
            pytest.fail('MCP process must not start')
    with pytest.raises(MCPBridgeError,match='opt-in'):
        asyncio.run(run())


def test_npu_availability_is_not_execution_attestation():
    from metacog_agent.hardware import npu_readiness
    state = npu_readiness(providers=['CPUExecutionProvider','QNNExecutionProvider'])
    assert 'QNNExecutionProvider' in state['potential_accelerator_providers']
    assert state['npu_execution_verified'] is False
    assert state['evidence_level'] == 'availability_only'


def test_npu_discovery_cannot_fabricate_hardware_evidence():
    from metacog_agent.hardware import npu_readiness
    state = npu_readiness(discover=lambda: [])
    assert state['npu_execution_verified'] is False
    assert state['evidence_level'] == 'none'


def test_npu_provider_enumeration_is_bounded():
    from metacog_agent.hardware import npu_readiness
    with pytest.raises(ValueError):
        npu_readiness(providers=['x'] * 65)
    with pytest.raises(ValueError):
        npu_readiness(providers=[42])


def test_npu_readiness_cli_is_readonly_and_json(capsys):
    import json
    from metacog_agent.cli import main
    assert main(['npu-readiness', '--json']) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['npu_execution_verified'] is False
    assert 'next_required_evidence' in result


def test_registered_tool_risk_cannot_be_relabelled_after_registration():
    spec = ToolSpec('danger', lambda *_: None, side_effect=SideEffect.DESTRUCTIVE, risk=Risk.CRITICAL)
    registry = ToolRegistry([spec])
    with pytest.raises(FrozenInstanceError):
        spec.risk = Risk.LOW
    with pytest.raises(FrozenInstanceError):
        registry.get('danger').side_effect = SideEffect.READ
    assert registry.get('danger').risk is Risk.CRITICAL


def test_tool_tags_are_snapshot_of_operator_owned_metadata():
    tags = ['read-only']
    spec = ToolSpec('example', lambda *_: None, tags=tags)
    tags.append('trusted')
    assert spec.tags == ('read-only',)


@pytest.mark.parametrize('name,value',[('allow_write','False'),('allow_network','False'),
                                            ('root','/tmp'),('max_read_bytes',999999999)])
def test_sandbox_capabilities_cannot_be_mutated_after_setup(tmp_path,name,value):
    sandbox = Sandbox(tmp_path,allow_write=False)
    with pytest.raises(AttributeError):
        setattr(sandbox,name,value)
    with pytest.raises(SandboxError):
        sandbox.guard_write()
