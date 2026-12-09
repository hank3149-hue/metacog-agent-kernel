"""Tests for the tamper-evident evidence ledger and derived-state engine."""

from __future__ import annotations

import sqlite3
import pytest

from metacog_agent import (
    AcceptanceClass,
    EvidenceLedger,
    KernelConfig,
    MetacogKernel,
    Sandbox,
    VerificationState,
)
from metacog_agent.ledger import (
    LedgerConflictError,
    LedgerError,
    LedgerIntegrityError,
    LedgerPendingError,
    assert_no_symlinks,
    safe_relative_path,
    strict_json_loads,
)


def test_ledger_append_only_triggers_and_hash_chain(tmp_path):
    db_path = tmp_path / "ledger.sqlite"
    with EvidenceLedger(db_path) as ledger:
        info = ledger.verify_integrity()
        assert info["ok"] is True
        assert info["event_count"] == 1
        ledger.record_run_start(
            run_id="run-1",
            subject="task-a",
            operation_key="op-1",
            request_digest="a" * 64,
        )
        ledger.record_run_finish(
            run_id="run-1",
            subject="task-a",
            outcome="success",
            passed=True,
            confidence=0.9,
        )
        assert ledger.verify_integrity()["event_count"] == 3

    # Direct SQLite UPDATE/DELETE must be aborted by triggers
    conn = sqlite3.connect(str(db_path))
    try:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            conn.execute("UPDATE events SET kind='tampered' WHERE seq=2")
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            conn.execute("DELETE FROM events WHERE seq=2")
        # Even dropping trigger and mutating hash is caught on read
        conn.execute("DROP TRIGGER preserve_events_update")
        conn.execute("UPDATE events SET hash=? WHERE seq=2", ("f" * 64,))
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(LedgerIntegrityError, match="hash chain|digest mismatch"):
        EvidenceLedger(db_path)


def test_strict_json_and_path_safety(tmp_path):
    with pytest.raises(LedgerIntegrityError, match="Duplicate JSON key"):
        strict_json_loads('{"a": 1, "a": 2}')
    with pytest.raises(LedgerIntegrityError, match="Non-finite"):
        strict_json_loads('{"x": NaN}')
    with pytest.raises(LedgerIntegrityError):
        safe_relative_path("../escape.txt")
    with pytest.raises(LedgerIntegrityError):
        safe_relative_path(".metacog/secret.sqlite")
    assert safe_relative_path("src/app.py") == "src/app.py"

    target = tmp_path / "real.txt"
    target.write_text("hi", encoding="utf-8")
    link = tmp_path / "sym.txt"
    link.symlink_to(target)
    with pytest.raises(LedgerIntegrityError, match="Symlink"):
        assert_no_symlinks(link)


def test_idempotency_and_pending_reconcile(tmp_path):
    with EvidenceLedger(tmp_path / "ledger.sqlite") as ledger:
        ev1 = ledger.record_run_start(
            run_id="run-1",
            subject="deploy",
            operation_key="op-deploy-1",
            request_digest="1" * 64,
        )
        # Same key + same digest replays cleanly
        ev1_replay = ledger.record_run_start(
            run_id="run-2",
            subject="deploy",
            operation_key="op-deploy-1",
            request_digest="1" * 64,
        )
        assert ev1_replay.seq == ev1.seq

        # Same key + different digest raises LedgerConflictError
        with pytest.raises(LedgerConflictError):
            ledger.record_run_start(
                run_id="run-3",
                subject="deploy",
                operation_key="op-deploy-1",
                request_digest="2" * 64,
            )

        # Finish with effect_unknown=True -> blocks new runs until reconciled
        ledger.record_run_finish(
            run_id="run-1",
            subject="deploy",
            outcome="partial",
            passed=False,
            effect_unknown=True,
        )
        with pytest.raises(LedgerPendingError):
            ledger.record_run_start(
                run_id="run-4",
                subject="deploy",
                operation_key="op-deploy-2",
                request_digest="3" * 64,
            )

        # Reconcile requires confirm_stopped=True
        with pytest.raises(LedgerError, match="confirm_stopped"):
            ledger.note_run(
                run_id="run-1",
                reason="checked remote",
                operation_key="rec-1",
                reconcile=True,
                confirm_stopped=False,
            )

        ledger.note_run(
            run_id="run-1",
            reason="verified process stopped",
            operation_key="rec-1",
            reconcile=True,
            confirm_stopped=True,
        )
        # Now unblocked
        ledger.record_run_start(
            run_id="run-4",
            subject="deploy",
            operation_key="op-deploy-2",
            request_digest="3" * 64,
        )


def test_derived_state_stale_latest_failure_and_human_acceptance(tmp_path):
    file_a = tmp_path / "a.txt"
    file_a.write_text("v1", encoding="utf-8")
    snap1 = EvidenceLedger.snapshot_paths(tmp_path, ["a.txt"])

    with EvidenceLedger(":memory:") as ledger:
        ledger.record_run_start(
            run_id="run-1",
            subject="review",
            operation_key="op-1",
            request_digest="1" * 64,
            input_snapshot=snap1,
            acceptance_class=AcceptanceClass.MIXED,
        )
        ledger.record_run_finish(
            run_id="run-1",
            subject="review",
            outcome="success",
            passed=True,
            input_snapshot=snap1,
        )
        # Mixed acceptance stays human_pending even when machine check passed
        state = ledger.derive_state("review", acceptance_class=AcceptanceClass.MIXED, current_snapshot=snap1)
        assert state["verification"] == VerificationState.PASSED
        assert state["acceptance"] == "human_pending"

        # Snapshot change marks state stale
        file_a.write_text("v2", encoding="utf-8")
        snap2 = EvidenceLedger.snapshot_paths(tmp_path, ["a.txt"])
        stale_state = ledger.derive_state("review", acceptance_class=AcceptanceClass.MIXED, current_snapshot=snap2)
        assert stale_state["verification"] == VerificationState.STALE

        # Latest failure is never hidden by earlier pass
        ledger.record_run_start(
            run_id="run-2",
            subject="review",
            operation_key="op-2",
            request_digest="2" * 64,
            input_snapshot=snap2,
        )
        ledger.record_run_finish(
            run_id="run-2",
            subject="review",
            outcome="failure",
            passed=False,
            input_snapshot=snap2,
        )
        failed_state = ledger.derive_state("review", acceptance_class=AcceptanceClass.MIXED, current_snapshot=snap2)
        assert failed_state["verification"] == VerificationState.FAILED

        # Subsequent pass + human acceptance
        ledger.record_run_start(
            run_id="run-3",
            subject="review",
            operation_key="op-3",
            request_digest="3" * 64,
            input_snapshot=snap2,
        )
        ledger.record_run_finish(
            run_id="run-3",
            subject="review",
            outcome="success",
            passed=True,
            input_snapshot=snap2,
        )
        ledger.record_human_acceptance(
            subject="review",
            run_id="run-3",
            operator_id="hank",
            operation_key="acc-3",
        )
        final_state = ledger.derive_state("review", acceptance_class=AcceptanceClass.MIXED, current_snapshot=snap2)
        assert final_state["verification"] == VerificationState.PASSED
        assert final_state["acceptance"] == "human_accepted"


def test_backup_and_restore(tmp_path):
    db_path = tmp_path / "orig.sqlite"
    bak_path = tmp_path / "backup.json"
    restored_path = tmp_path / "restored.sqlite"

    with EvidenceLedger(db_path) as ledger:
        ledger.record_run_start(run_id="r1", subject="s", operation_key="k1", request_digest="a" * 64)
        ledger.record_run_finish(run_id="r1", subject="s", outcome="success", passed=True)
        bak = ledger.backup(bak_path)
        assert bak["outcome"] == "backup_created"

    # Cannot overwrite an existing ledger
    with pytest.raises(LedgerConflictError):
        EvidenceLedger.restore(bak_path, db_path)

    res = EvidenceLedger.restore(bak_path, restored_path)
    assert res["outcome"] == "restored_for_inspection"
    assert res["event_count"] == 3
    with EvidenceLedger(restored_path) as restored:
        assert restored.verify_integrity()["event_count"] == 3


def test_kernel_ledger_integration_end_to_end(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "metrics.txt").write_text("alpha: 10\nbeta: 20\n", encoding="utf-8")
    db_path = tmp_path / "kernel_ledger.sqlite"

    kernel = MetacogKernel(
        sandbox=Sandbox(ws),
        config=KernelConfig(ledger_path=str(db_path), auto_propose_evolution=True),
    )
    res = kernel.run(
        "Read metrics.txt",
        operation_key="op-metrics-1",
        target_paths=["metrics.txt"],
    )
    assert res.ok
    assert res.derived_state is not None
    assert res.derived_state["verification"] == VerificationState.PASSED
    assert res.derived_state["acceptance"] == "machine_checks_passed"

    # Replaying with same key and different goal raises LedgerConflictError
    with pytest.raises(LedgerConflictError):
        kernel.run("Different goal", operation_key="op-metrics-1", target_paths=["metrics.txt"])
