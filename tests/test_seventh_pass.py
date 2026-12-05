"""Independent stress and evidence-boundary regression tests (all synthetic data)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from metacog_agent.memory import MemoryStore
from metacog_agent.models import Lesson


def _lesson(successes=1):
    return Lesson(key="proof:concurrent", kind="policy", trigger="audit", advice="validate", weight=0.5,
                  successes=successes)


@pytest.mark.parametrize("operation", ["upsert", "reinforce"])
def test_concurrent_updates_across_independent_connections_preserve_all_evidence(tmp_path, operation):
    db = tmp_path / "episodes.sqlite"
    stores = [MemoryStore(db) for _ in range(4)]
    try:
        stores[0].upsert_lesson(_lesson())

        def worker(index):
            for _ in range(40):
                if operation == "upsert":
                    stores[index].upsert_lesson(_lesson())
                else:
                    assert stores[index].reinforce("proof:concurrent", True, amount=0.0)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(worker, range(4)))
        lesson = stores[0].get_lesson("proof:concurrent")
        assert lesson is not None
        assert lesson.successes == 161
    finally:
        for s in stores:
            s.close()


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), -0.3, "1", True])
def test_invalid_reinforcement_amount_never_enters_memory(memory, invalid):
    memory.upsert_lesson(_lesson())
    with pytest.raises(ValueError):
        memory.reinforce("proof:concurrent", True, amount=invalid)
    assert memory.get_lesson("proof:concurrent").successes == 1


def test_invalid_decay_half_life_refused(memory):
    memory.upsert_lesson(_lesson())
    with pytest.raises(ValueError):
        memory.decay(0)
    with pytest.raises(ValueError):
        memory.decay(float('nan'))
    assert memory.get_lesson("proof:concurrent").successes == 1


def test_invalid_lesson_evidence_cannot_poison_storage(memory):
    with pytest.raises(ValueError):
        memory.upsert_lesson(Lesson(key='proof:concurrent',kind='policy',trigger='audit',advice='validate',weight=float('nan')))
    assert memory.get_lesson('proof:concurrent') is None


def test_upsert_and_reinforce_stay_consistent_in_same_connection_threads(tmp_path):
    store=MemoryStore(tmp_path/'shared.sqlite')
    store.upsert_lesson(_lesson())
    def work(_):
        for _ in range(20):
            store.reinforce('proof:concurrent',True,amount=0.0)
    try:
        with ThreadPoolExecutor(max_workers=4) as ex:
            list(ex.map(work,range(4)))
        assert store.get_lesson('proof:concurrent').successes==81
    finally:
        store.close()

from metacog_agent.approvals import ApprovalLedger
from metacog_agent.guardrail import ApprovalRequest
from metacog_agent.models import Risk


def _approval(path="report.txt", goal="write report"):
    return ApprovalRequest(tool="write_text", args={"path":path, "tags":[{"run": 1}]},
                           risk=Risk.HIGH, risk_score=0.75, confidence=0.6, reasons=[],
                           goal=goal, dry_run=False)


def test_action_approval_exact_actor_arguments_goal_and_single_use(tmp_path):
    with ApprovalLedger(tmp_path / "approvals.sqlite") as ledger:
        request = _approval()
        token = ledger.issue("operator-1", request)
        assert not ledger.consume("wrong-actor", token, request)
        assert not ledger.consume("operator-1", token, _approval(path="another.txt"))
        assert not ledger.consume("operator-1", token, _approval(goal="different goal"))
        assert not ledger.consume("operator-1", token, _approval(path="report.txt",goal="write report invalid"))
        assert ledger.bind("operator-1", token)(request)
        assert not ledger.bind("operator-1", token)(request)


def test_expired_approval_fails_closed(tmp_path):
    clock = [100.0]
    with ApprovalLedger(tmp_path / "grants.sqlite", clock=lambda: clock[0]) as ledger:
        req = _approval()
        token = ledger.issue("operator", req, ttl_seconds=1)
        clock[0] = 101.0
        assert not ledger.consume("operator", token, req)


def test_approvals_are_atomic_across_independent_connections(tmp_path):
    db = tmp_path / "shared-approval.sqlite"
    ledgers = [ApprovalLedger(db) for _ in range(4)]
    try:
        request = _approval()
        token = ledgers[0].issue("authorized", request)
        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(lambda ledger: ledger.consume("authorized", token, request), ledgers))
        assert sorted(outcomes) == [False, False, False, True]
    finally:
        for ledger in ledgers:
            ledger.close()


def test_malformed_approval_never_issues_and_no_plaintext_args_stored(tmp_path):
    import sqlite3
    db = tmp_path / "secure.sqlite"
    with ApprovalLedger(db) as ledger:
        req = _approval(path="synthetic-secret-marker")
        token = ledger.issue("operator", req)
        req.args["tags"][0]["run"] = 2
        assert not ledger.consume("operator", token, req)
        req.args["tags"][0]["run"] = 1
        assert ledger.consume("operator", token, req)
        req.confidence = float('nan')
        with pytest.raises(ValueError):
            ledger.issue("operator", req)
    with sqlite3.connect(db) as conn:
        schema = conn.execute("SELECT * FROM approval_grants").fetchall()
    serialized = repr(schema)
    assert token not in serialized
    assert 'synthetic-secret-marker' not in serialized


def test_replay_stays_consumed_after_ledger_reopen(tmp_path):
    db = tmp_path / "persistent.sqlite"
    req = _approval()
    with ApprovalLedger(db) as first:
        grant = first.issue("operator", req)
        assert first.consume("operator", grant, req)
    with ApprovalLedger(db) as second:
        assert not second.consume("operator", grant, req)


def test_external_approver_exception_is_refused_not_promoted_to_execution(make_kernel, tmp_path):
    from metacog_agent.guardrail import GuardrailPolicy
    from metacog_agent.kernel import KernelConfig
    (tmp_path/'metrics.txt').write_text('4\n5\n',encoding='utf-8')

    def unavailable(_request):
        raise RuntimeError('approval provider unavailable')

    kernel=make_kernel(approver=unavailable, policy=GuardrailPolicy(min_confidence=0.99),
                       config=KernelConfig(max_attempts=1,rollback_on_failure=True))
    result=kernel.run('Summarize the numbers in metrics.txt')
    assert not result.ok
    assert not (tmp_path/'summary.md').exists()
    assert result.actions and result.actions[0].denied
    assert any(e.get('event')=='approval_error' for e in kernel.trace.events)


def test_memory_decay_applies_to_more_than_default_list_page(memory):
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(timezone.utc)-timedelta(days=60)).isoformat()
    for i in range(210):
        item = Lesson(key=f'page:{i}', kind='policy', trigger='test', advice='ok',
                      weight=0.75, last_seen=old)
        memory.upsert_lesson(item)
    touched = memory.decay(30)
    assert touched == 210
    assert all(memory.get_lesson(f'page:{i}').weight < 0.75 for i in range(210))


def test_unsupported_memory_schema_does_not_silently_continue(tmp_path):
    import sqlite3
    db=tmp_path/'version.sqlite'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE schema_info (version INTEGER NOT NULL)')
        conn.execute('INSERT INTO schema_info VALUES (999)')
    with pytest.raises(RuntimeError, match='schema'):
        MemoryStore(db)


def _external_process_updates(path: str, count: int) -> None:
    # Use only stdlib; child processes share a persistent SQLite path.
    store=MemoryStore(path)
    try:
        for _ in range(count):
            store.upsert_lesson(_lesson())
    finally:
        store.close()


def test_concurrent_updates_across_processes(tmp_path):
    import multiprocessing
    db=tmp_path/'processes.sqlite'
    with MemoryStore(db) as s:
        s.upsert_lesson(_lesson())
    ctx=multiprocessing.get_context('spawn')
    processes=[ctx.Process(target=_external_process_updates,args=(str(db),15)) for _ in range(3)]
    for p in processes:
        p.start()
    for p in processes:
        p.join(timeout=15)
        if p.is_alive():
            p.terminate()
            p.join(timeout=5)
            pytest.fail('SQLite worker did not finish')
        assert p.exitcode==0
    with MemoryStore(db) as s:
        assert s.get_lesson('proof:concurrent').successes==46
