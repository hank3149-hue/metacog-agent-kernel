"""Fourth-pass regressions against 0.2.1.dev1 (commit 0225ef2).

Defect tests failed on that baseline and pass now. Compatibility tests
(``*_still_work``, regex semantics, hostile environment) and the integer
pre-check equivalence cases pass on both: they guard against regressions
rather than prove a defect. The catastrophic-regex test is not run against
the baseline because it never terminates there. See
docs/hardening-audit-2026-12-06-pass4.md for the per-test baseline record.
"""
from __future__ import annotations

import socket
import sys
import time
import tracemalloc

import pytest

from metacog_agent.guardrail import Guardrail, GuardrailPolicy, deny_all
from metacog_agent.kernel import KernelConfig, MetacogKernel
from metacog_agent.memory import MemoryStore
from metacog_agent.models import Episode, Outcome, Risk
from metacog_agent.planner import DAGPlan, SubTask, TaskNode
from metacog_agent.tools import (
    Sandbox, SandboxError, SideEffect, ToolContext, ToolError, ToolSpec, ToolTimeout,
    _regex_is_linear, default_registry,
)


def _calc(tmp_path, expression):
    return default_registry().invoke("calc", {"expression": expression}, ToolContext(Sandbox(tmp_path)))


class _FixedPlanner:
    def __init__(self, *plans, replan=None):
        self._plans, self._replan = plans, replan

    def propose(self, observation):
        return [plan(observation.goal) for plan in self._plans]

    def replan(self, observation, plan, critique, actions):
        return [self._replan(observation.goal)] if self._replan else []


def _plan(goal, nodes, criteria, confidence=0.9):
    return DAGPlan(goal=goal, name="fixed", hypothesis="h",
                   subtasks=[SubTask("s", "s", [n.id for n in nodes])], nodes=nodes,
                   success_criteria=criteria, confidence=confidence, risk=0.3)


# --- P4-01/02: resource cost must be rejected before evaluation ---------------
@pytest.mark.parametrize("expression", ["[0]*10**7", "10**7*[0]", "-[1]", "[1]+[2]"])
def test_calc_rejects_array_arithmetic_before_allocation(tmp_path, expression):
    tracemalloc.start()
    try:
        with pytest.raises(ToolError):
            _calc(tmp_path, expression)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 5_000_000  # baseline allocated ~80 MB for [0]*10**7


@pytest.mark.parametrize("expression", ["round(7, -10**6)", "round(7, 10**6)", "round(7.5, -65)"])
def test_calc_round_digits_are_bounded_before_evaluation(tmp_path, expression):
    started = time.perf_counter()
    with pytest.raises(ToolError, match="round digits"):
        _calc(tmp_path, expression)
    assert time.perf_counter() - started < 0.05


@pytest.mark.parametrize("expression", ["((2**63)**16)*((2**63)**17)", "(2**64)**40", "(2**63)**64"])
def test_calc_integer_cost_checked_before_multiplication(tmp_path, expression):
    with pytest.raises(ToolError, match="2048-bit"):
        _calc(tmp_path, expression)


# --- P4-03: only real numbers, no raw exceptions -----------------------------
@pytest.mark.parametrize("expression", ["(-8)**0.5", "(-8)**-0.5", "min()", "sum(1, [2])",
                                        "1+[1]", "abs()", "max([])", "round(1, 2, 3)"])
def test_calc_never_returns_non_real_or_raw_exceptions(tmp_path, expression):
    with pytest.raises(ToolError):
        _calc(tmp_path, expression)


@pytest.mark.parametrize("expression,value", [
    ("round(2.567, 2)", 2.57), ("round(1234, -2)", 1200), ("sum([1, 2, 3])", 6),
    ("max(1, 5, 3)", 5), ("min([4, 2])", 2), ("(-8)**2", 64), ("2**-1", 0.5),
    ("sqrt(16)", 4.0), ("((2**63)**16)*((2**63)**15)", 2**(63*31)), ("[1, 2]", [1, 2]),
])
def test_calc_legitimate_expressions_still_work(tmp_path, expression, value):
    assert _calc(tmp_path, expression)["value"] == value


# --- P4-04: a buggy tool must not abort accounting or rollback ---------------
def test_unexpected_tool_exception_is_recorded_and_rolled_back(tmp_path):
    registry = default_registry()

    def broken(ctx, args):
        raise RuntimeError("secret-bearing message must not be echoed")

    registry.add(ToolSpec(name="broken", fn=broken, side_effect=SideEffect.READ, risk=Risk.LOW))
    planner = _FixedPlanner(lambda goal: _plan(goal, [
        TaskNode("w", "write_text", {"path": "out.txt", "text": "new"}),
        TaskNode("b", "broken", {}, depends_on=["w"]),
    ], [{"kind": "node_ok", "node": "b"}]))
    kernel = MetacogKernel(sandbox=Sandbox(tmp_path), tools=registry, planner=planner,
                           config=KernelConfig(max_attempts=1, rollback_on_failure=True))
    result = kernel.run("write then call a broken tool")
    assert result.outcome is not Outcome.SUCCESS
    failed = [a for a in result.actions if a.step.tool == "broken"][0]
    assert failed.error == "unexpected RuntimeError raised by tool"
    assert "secret" not in failed.error
    assert not (tmp_path / "out.txt").exists()  # rollback ran
    assert len(kernel.memory.episodes()) == 1  # consolidation ran


def test_crash_of_effectful_tool_halts_with_unknown_effects(tmp_path):
    registry = default_registry()

    def half_write(ctx, args):
        (tmp_path / "ledger.txt").write_text("debit\n")
        raise RuntimeError("crashed after mutating")

    registry.add(ToolSpec(name="half_write", fn=half_write, side_effect=SideEffect.WRITE, risk=Risk.LOW))
    make = lambda goal: _plan(goal, [TaskNode("w", "half_write", {})], [{"kind": "node_ok", "node": "w"}])
    kernel = MetacogKernel(sandbox=Sandbox(tmp_path), tools=registry,
                           planner=_FixedPlanner(make, replan=make), config=KernelConfig(max_attempts=3))
    result = kernel.run("post a debit")
    assert len(result.actions) == 1 and result.actions[0].side_effects_unknown is True
    assert "side effects are unknown" in (result.stopped_reason or "")


# --- P4-05: rollback evidence is per action, never per tool name -------------
def test_failed_rollback_is_not_reported_as_rolled_back(tmp_path):
    registry = default_registry()

    def tamper(ctx, args):
        (tmp_path / "b.txt").write_text("third-party edit")
        raise ToolError("forced failure")

    registry.add(ToolSpec(name="tamper", fn=tamper, side_effect=SideEffect.READ, risk=Risk.LOW))
    planner = _FixedPlanner(lambda goal: _plan(goal, [
        TaskNode("a", "write_text", {"path": "a.txt", "text": "A"}),
        TaskNode("b", "write_text", {"path": "b.txt", "text": "B"}),
        TaskNode("t", "tamper", {}, depends_on=["a", "b"]),
    ], [{"kind": "node_ok", "node": "t"}]))
    kernel = MetacogKernel(sandbox=Sandbox(tmp_path), tools=registry, planner=planner,
                           config=KernelConfig(max_attempts=1, rollback_on_failure=True))
    result = kernel.run("write two files")
    records = {a.node_id: a for a in result.actions if a.step.tool == "write_text"}
    assert records["a"].rolled_back is True and records["a"].rollback_error is None
    assert records["b"].rolled_back is False
    assert "changed after this write" in records["b"].rollback_error
    assert (tmp_path / "b.txt").read_text() == "third-party edit"
    serialized = records["b"].to_dict()
    assert serialized["rolled_back"] is False and serialized["rollback_error"]


# --- P4-06: memory may never widen authority ---------------------------------
def _run_low_confidence_write(tmp_path, memory):
    planner = _FixedPlanner(lambda goal: _plan(goal, [
        TaskNode("w", "write_text", {"path": "note.txt", "text": "x"}),
    ], [{"kind": "file_exists", "target": "note.txt"}], confidence=0.40))
    sandbox = Sandbox(tmp_path)
    kernel = MetacogKernel(sandbox=sandbox, memory=memory, planner=planner,
                           guardrail=Guardrail(GuardrailPolicy(), sandbox=sandbox, approver=deny_all),
                           config=KernelConfig(max_attempts=1))
    return kernel.run("save quarterly budget note")


@pytest.mark.parametrize("related", [False, True])
def test_successful_episodes_cannot_turn_ask_into_allow(tmp_path, related):
    memory = MemoryStore(":memory:")
    goal = "save quarterly budget note" if related else "inspect the zebra photographs"
    for i in range(6):
        memory.add_episode(Episode(id=f"e{i}", goal=goal, outcome=Outcome.SUCCESS, reward=1.0,
                                   confidence=0.9, intent="write"))
    result = _run_low_confidence_write(tmp_path, memory)
    assert not (tmp_path / "note.txt").exists()
    assert result.stopped_reason == "approval required for `write_text`"
    assert result.plan.authority_confidence() <= 0.40


def test_unrelated_episodes_are_not_evidence(tmp_path):
    memory = MemoryStore(":memory:")
    memory.add_episode(Episode(id="z", goal="inspect the zebra photographs", outcome=Outcome.SUCCESS,
                               reward=1.0, confidence=0.9, intent="inspect"))
    assert memory.recall_episodes("save quarterly budget note")  # legacy blend still ~0.4
    assert memory.recall_episodes("save quarterly budget note", require_overlap=True) == []


def test_failed_episodes_still_make_the_kernel_more_cautious(tmp_path):
    memory = MemoryStore(":memory:")
    for i in range(6):
        memory.add_episode(Episode(id=f"f{i}", goal="save quarterly budget note", outcome=Outcome.FAILURE,
                                   reward=0.0, confidence=0.9, intent="write"))
    planner = _FixedPlanner(lambda goal: _plan(goal, [
        TaskNode("w", "write_text", {"path": "note.txt", "text": "x"}),
    ], [{"kind": "file_exists", "target": "note.txt"}], confidence=0.60))
    sandbox = Sandbox(tmp_path)
    kernel = MetacogKernel(sandbox=sandbox, memory=memory, planner=planner,
                           guardrail=Guardrail(GuardrailPolicy(), sandbox=sandbox, approver=deny_all),
                           config=KernelConfig(max_attempts=1))
    result = kernel.run("save quarterly budget note")
    assert result.plan.authority_confidence() < 0.60
    assert not (tmp_path / "note.txt").exists()


# --- P4-07: a timeout is not a cancellation ----------------------------------
def test_timed_out_effectful_tool_is_not_retried(tmp_path):
    registry = default_registry()
    calls = []

    def slow_write(ctx, args):
        calls.append(1)
        time.sleep(0.4)
        with open(tmp_path / "ledger.txt", "a") as handle:
            handle.write("debit\n")
        return {"ok": True}

    registry.add(ToolSpec(name="slow_write", fn=slow_write, side_effect=SideEffect.WRITE,
                          risk=Risk.MEDIUM, timeout_s=0.05))
    make = lambda goal: _plan(goal, [TaskNode("w", "slow_write", {})], [{"kind": "node_ok", "node": "w"}])
    kernel = MetacogKernel(sandbox=Sandbox(tmp_path), tools=registry,
                           planner=_FixedPlanner(make, replan=make), config=KernelConfig(max_attempts=3))
    result = kernel.run("post one debit")
    time.sleep(0.8)
    assert len(calls) == 1
    assert (tmp_path / "ledger.txt").read_text() == "debit\n"
    assert result.actions[0].side_effects_unknown is True
    assert result.outcome is not Outcome.SUCCESS


def test_timeout_reports_whether_call_may_still_run(tmp_path):
    registry = default_registry()
    registry.add(ToolSpec(name="nap", fn=lambda ctx, args: time.sleep(0.3), timeout_s=0.02))
    with pytest.raises(ToolTimeout) as info:
        registry.invoke("nap", {}, ToolContext(Sandbox(tmp_path)))
    assert info.value.still_running is True
    assert "effects are unknown" in str(info.value)


# --- P4-08: super-linear regexes run in a killable process -------------------
@pytest.mark.parametrize("pattern,linear", [
    ("credential_canary", True), ("^abc$", True), (r"[a-z]\d.", True), ("(?:abc)", True),
    ("(a+)+$", False), ("ab|cd", False), ("a|b", True), (r"(a)\1", False), ("x*", False), ("(?=a)", False),
    ("a{2}", False),
])
def test_regex_linearity_classifier_is_conservative(pattern, linear):
    assert _regex_is_linear(pattern, 0) is linear


def test_catastrophic_regex_is_terminated_not_leaked(tmp_path):
    (tmp_path / "r.txt").write_text("a" * 28 + "!\n")
    started = time.perf_counter()
    with pytest.raises(ToolError, match="deadline"):
        default_registry().invoke("grep", {"pattern": "(a+)+$", "path": "r.txt"},
                                  ToolContext(Sandbox(tmp_path)), timeout_s=30)
    assert time.perf_counter() - started < 10


def test_isolated_regex_results_match_in_process_semantics(tmp_path):
    (tmp_path / "a.txt").write_text("alpha 12\nbeta\nÄLPHA 7\n", encoding="utf-8")
    ctx = ToolContext(Sandbox(tmp_path))
    isolated = default_registry().invoke("grep", {"pattern": r"lpha \d+", "path": "a.txt"}, ctx)
    assert [(m["line"], m["text"]) for m in isolated["matches"]] == [(1, "alpha 12"), (3, "ÄLPHA 7")]


# --- P4-09: an allowlisted name is not an allowlisted destination ------------
@pytest.mark.parametrize("answers", [
    [("127.0.0.1", 443)], [("10.0.0.5", 443)], [("169.254.169.254", 443)],
    [("::1", 443, 0, 0)], [("::ffff:127.0.0.1", 443, 0, 0)], [("fd00::1", 443, 0, 0)],
    [("93.184.216.34", 443), ("127.0.0.1", 443)],  # mixed answer set
])
def test_fetch_refuses_non_public_resolution_before_connecting(tmp_path, monkeypatch, answers):
    dialled = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET6 if ":" in a[0] else socket.AF_INET, socket.SOCK_STREAM, 6, "", a)
                for a in answers]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: dialled.append(a))
    monkeypatch.setattr(socket.socket, "connect", lambda self, address: dialled.append(address))
    sandbox = Sandbox(tmp_path, allow_network=True, allowed_http_hosts=("api.example.com",))
    with pytest.raises(SandboxError, match="non-public"):
        default_registry().invoke("fetch_text", {"url": "https://api.example.com/x"}, ToolContext(sandbox))
    assert dialled == []


# --- hygiene: declared capability matches the implementation -----------------
def test_remove_path_description_matches_single_file_capability():
    spec = default_registry().get("remove_path")
    assert "directory" not in spec.description.lower().replace("no directories", "")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell semantics")
def test_regex_worker_ignores_hostile_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONSTARTUP", str(tmp_path / "boom.py"))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    (tmp_path / "json.py").write_text("raise SystemExit('planted module executed')")
    (tmp_path / "t.txt").write_text("aa\n")
    monkeypatch.chdir(tmp_path)  # the planted module sits in the worker's cwd
    result = default_registry().invoke("grep", {"pattern": "a+", "path": "t.txt"}, ToolContext(Sandbox(tmp_path)))
    assert result["count"] == 1


# --- self-attack on the P4-06 fix: calibration must not be laundered ---------
def test_replan_derives_from_authority_not_calibrated_score():
    from metacog_agent.models import ActionRecord, Critique, Step
    from metacog_agent.planner import HeuristicPlanner, Observation

    plan = DAGPlan(goal="g", name="p", hypothesis="h", nodes=[
        TaskNode("a", "list_dir", {"path": "."}), TaskNode("b", "read_text", {"path": "x"}),
    ], success_criteria=[{"kind": "node_ok", "node": "a"}], confidence=0.9, prior_confidence=0.5)
    failed = ActionRecord(step=Step("read_text", {"path": "x"}), ok=False, node_id="b", error="boom")
    observation = Observation(goal="g", intent="generic", context={}, episodes=[], lessons=[],
                              tools=[], workspace_files=[], novelty=1.0)
    repaired = HeuristicPlanner().replan(observation, plan, Critique(ok=False, score=0.0), [failed])[0]
    assert repaired.confidence == pytest.approx(0.35)


def test_async_reader_gates_on_authority_confidence(tmp_path):
    import asyncio
    from metacog_agent.async_dag import execute_readonly_dag
    from metacog_agent.guardrail import Budget

    (tmp_path / "a.txt").write_text("x")
    sandbox = Sandbox(tmp_path)
    plan = DAGPlan(goal="g", name="p", hypothesis="h", nodes=[TaskNode("r", "read_text", {"path": "a.txt"})],
                   confidence=0.95, prior_confidence=0.10)
    result = asyncio.run(execute_readonly_dag(
        plan, guardrail=Guardrail(GuardrailPolicy(), sandbox=sandbox, approver=deny_all), registry=default_registry(),
        sandbox=sandbox, budget=Budget(), allowed_tools={"read_text"}))
    assert result.nodes[0].state == "denied"
