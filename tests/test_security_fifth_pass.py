"""Fifth-pass counterexamples: independent verification and historical source integrity."""
from __future__ import annotations
import importlib.util
import subprocess
from pathlib import Path
import pytest
from metacog_agent import MetacogKernel, Sandbox
from metacog_agent.kernel import KernelConfig
from metacog_agent.models import Critique, Outcome
from metacog_agent.planner import DAGPlan, TaskNode

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('repo_hygiene', ROOT/'scripts/check_repository_hygiene.py')
hygiene = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hygiene)


def _write_plan(goal):
    return DAGPlan(goal=goal, name='isolated', hypothesis='bounded write',
                   nodes=[TaskNode('w','write_text',{'path':'out.txt','text':'new'})],
                   success_criteria=[{'kind':'node_ok','node':'w'}],confidence=0.9,risk=0.2)

class _FixedPlanner:
    def propose(self, obs):
        return [_write_plan(obs.goal)]
    def replan(self, obs, plan, critique, actions):
        return []

class _FailingCritic:
    def verify(self, *args, **kwargs):
        raise RuntimeError('private content must not be echoed')

class _FailingReplanner(_FixedPlanner):
    def replan(self, *args):
        raise RuntimeError('private content must not be echoed')

class _RejectCritic:
    def verify(self, *args, **kwargs):
        return Critique(ok=False,score=0.0,reasons=['criteria not met'])

class _ContradictoryCritic:
    def verify(self, *args, **kwargs):
        return Critique(ok=True,score=1.0)

class _NaNCritic:
    def verify(self, *args, **kwargs):
        return Critique(ok=True,score=float('nan'))


def test_critic_exception_rolls_back_and_records_failed_run(tmp_path):
    k=MetacogKernel(sandbox=Sandbox(tmp_path),planner=_FixedPlanner(),critic=_FailingCritic(),
                    config=KernelConfig(max_attempts=1,rollback_on_failure=True))
    result=k.run('write then independently verify')
    assert result.outcome is not Outcome.SUCCESS
    assert 'critic' in (result.stopped_reason or '')
    assert not (tmp_path/'out.txt').exists()
    assert len(k.memory.episodes())==1
    assert 'private content' not in str(result.to_dict())


def test_replan_exception_does_not_abandon_rollback(tmp_path):
    k=MetacogKernel(sandbox=Sandbox(tmp_path),planner=_FailingReplanner(),critic=_RejectCritic(),
                    config=KernelConfig(max_attempts=2,rollback_on_failure=True))
    result=k.run('write, fail, and replan')
    assert result.outcome is not Outcome.SUCCESS
    assert 'replan' in (result.stopped_reason or '')
    assert not (tmp_path/'out.txt').exists()
    assert len(k.memory.episodes())==1


def test_critic_must_not_turn_failed_tool_into_success(tmp_path):
    class P(_FixedPlanner):
        def propose(self, obs):
            p=_write_plan(obs.goal)
            p.nodes=[TaskNode('nope','undefined_tool',{})]
            p.success_criteria=[{'kind':'node_ok','node':'nope'}]
            return [p]
    result=MetacogKernel(sandbox=Sandbox(tmp_path),planner=P(),critic=_ContradictoryCritic(),
                         config=KernelConfig(max_attempts=1)).run('impossible task')
    assert result.outcome is not Outcome.SUCCESS
    assert not result.critique.ok


def test_critic_nonfinite_score_fails_closed(tmp_path):
    result=MetacogKernel(sandbox=Sandbox(tmp_path),planner=_FixedPlanner(),critic=_NaNCritic(),
                         config=KernelConfig(max_attempts=1,rollback_on_failure=True)).run('bounded write')
    assert result.outcome is not Outcome.SUCCESS
    assert not (tmp_path/'out.txt').exists()


def test_embedded_definition_is_rejected_anywhere_in_text():
    fixture = '# public notes\n\n---\nname: example\ndescription: private definition\n---\nbody'
    assert hygiene.content_violation(fixture)


def test_historical_body_is_inspected_after_file_was_cleaned(tmp_path):
    repo=tmp_path/'repo';repo.mkdir()
    def git(*args):
        return subprocess.run(['git','-C',str(repo),*args],check=True,capture_output=True,text=True)
    git('init','-q')
    git('config','user.name','Fixture')
    git('config','user.email','fixture@example.invalid')
    (repo/'notes.txt').write_text('---\nname: specimen\ndescription: saved instructions\n---\nprivate content')
    git('add','notes.txt');git('commit','-qm','a historical reference')
    (repo/'notes.txt').write_text('safe public summary')
    git('add','notes.txt');git('commit','-qm','remove reference')
    assert hygiene.scan(repo,history=False)==[]
    problems=hygiene.scan(repo,history=True)
    assert any('history:' in p and 'content' in p for p in problems)


def test_hygiene_rejects_nested_archive_directory_aliases():
    assert hygiene.path_violation('assets/NESTED/skill.md')
    assert hygiene.path_violation('files/private.skill')


def test_private_reference_comparison_is_local_and_does_not_echo_text(tmp_path):
    reference = tmp_path/'private'; reference.mkdir()
    sample = 'alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon phi chi psi omega'
    (reference/'source.md').write_text(sample)
    project = tmp_path/'public'; project.mkdir()
    (project/'README.md').write_text('This is a public overview.\n\n' + sample)
    result = hygiene.scan(project, private_reference_dir=reference)
    assert len(result) == 1 and 'private reference overlap' in result[0]
    assert 'alpha beta' not in result[0]


def test_history_references_are_checked_without_copying_reference(tmp_path):
    reference=tmp_path/'local';reference.mkdir()
    passage='private sequence sequence-a beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau'
    (reference/'ref.txt').write_text(passage)
    repo=tmp_path/'public';repo.mkdir()
    def git(*args):
        return subprocess.run(['git','-C',str(repo),*args],check=True,capture_output=True,text=True)
    git('init','-q');git('config','user.name','Fixture');git('config','user.email','fixture@example.invalid')
    (repo/'notes.txt').write_text(passage)
    git('add','notes.txt');git('commit','-qm','add unrelated notes')
    (repo/'notes.txt').write_text('safe')
    git('add','notes.txt');git('commit','-qm','clean current tree')
    assert hygiene.scan(repo, private_reference_dir=reference)==[]
    detected=hygiene.scan(repo, history=True, private_reference_dir=reference)
    assert any('history:' in x and 'private reference overlap' in x for x in detected)


def test_privacy_history_includes_commit_message(tmp_path):
    repo=tmp_path/'repo';repo.mkdir()
    def git(*args):
        return subprocess.run(['git','-C',str(repo),*args],check=True,capture_output=True,text=True)
    git('init','-q');git('config','user.name','Fixture');git('config','user.email','fixture@example.invalid')
    (repo/'README.md').write_text('benign')
    git('add','README.md')
    # The message contains an illustrative generic definition, not private user data.
    git('commit','-qm','publish\n\n---\nname: specimen\ndescription: illustrative\n---\n')
    assert hygiene.scan(repo,history=False)==[]
    assert any('commit message' in x for x in hygiene.scan(repo,history=True))
