"""Tamper-evident append-only evidence ledger and evidence-derived state engine.

Fuses the evolutionary-harness data/evidence discipline into metacog-agent-kernel:

1. **Append-only hash-chained SQLite ledger** with ``BEFORE UPDATE`` and
   ``BEFORE DELETE`` triggers, ``PRAGMA quick_check``, canonical JSON encoding,
   and strict key/number validation (rejects duplicate keys and NaN/Infinity).
2. **Idempotency & operation-key conflict detection**: replaying the same
   ``operation_key`` with identical inputs reuses the recorded outcome; reusing
   an ``operation_key`` with different inputs raises ``LedgerConflictError``.
3. **Pending / effect-unknown gating**: an unfinished or ``effect_unknown``
   run blocks further state-mutating runs until explicitly invalidated or
   reconciled with operator confirmation.
4. **Evidence-first state derivation**: status is derived deterministically from
   input snapshots, rule versions, event watermarks, and latest run outcomes—
   never from agent self-narration. ``human_verifiable`` and ``mixed`` tasks
   retain ``human_pending`` even after machine checks pass.
5. **Safe backup & inspection restore**: validates every event hash in memory
   before writing and never overwrites an active ledger.

Zero external dependencies; pure Python standard library.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import getpass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import threading
from typing import Any, Iterator, Mapping, Sequence

__all__ = [
    "AcceptanceClass",
    "EvidenceLedger",
    "LedgerConflictError",
    "LedgerError",
    "LedgerIntegrityError",
    "LedgerPendingError",
    "RULE_VERSION",
    "STORAGE_VERSION",
    "VerificationState",
    "assert_no_symlinks",
    "canonical_json",
    "safe_relative_path",
    "sha256_hex",
    "strict_json_loads",
]

STORAGE_VERSION = 1
RULE_VERSION = "metacog-evidence-1"
ZERO_HASH = "0" * 64
MAX_JSON_BYTES = 64 * 1024 * 1024

EVENT_KINDS = frozenset({
    "initialized",
    "run_started",
    "run_finished",
    "run_invalidated",
    "run_reconciled",
    "candidate_recorded",
    "candidate_promoted",
    "human_accepted",
})

ACCEPTANCE_CLASSES = frozenset({"machine_verifiable", "human_verifiable", "mixed"})
VERIFICATION_STATES = frozenset({"passed", "failed", "unknown", "unverified", "stale", "blocked"})
_EFFECT_UNCERTAIN = frozenset({"timeout", "output_limit", "effect_unknown", "environment_failure"})
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class LedgerError(Exception):
    """Base error for evidence ledger operations."""


class LedgerIntegrityError(LedgerError):
    """Raised when hash chains, schemas, symlinks, or canonical JSON fail validation."""


class LedgerConflictError(LedgerError):
    """Raised when an operation key or candidate ID conflicts with prior history."""


class LedgerPendingError(LedgerError):
    """Raised when an unresolved/effect-unknown run blocks new execution."""


class AcceptanceClass:
    MACHINE_VERIFIABLE = "machine_verifiable"
    HUMAN_VERIFIABLE = "human_verifiable"
    MIXED = "mixed"


class VerificationState:
    PASSED = "passed"
    FAILED = "failed"
    UNKNOWN = "unknown"
    UNVERIFIED = "unverified"
    STALE = "stale"
    BLOCKED = "blocked"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _current_actor() -> str:
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return f"uid-{os.getuid()}" if hasattr(os, "getuid") else "unknown"


def canonical_json(value: Any) -> str:
    """Serialize *value* deterministically; rejects NaN/Infinity."""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise LedgerIntegrityError(f"Non-canonical or non-finite JSON value: {exc}") from exc


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def strict_json_loads(raw: str | bytes) -> Any:
    """Parse JSON while rejecting duplicate keys and non-finite constants."""
    if isinstance(raw, bytes):
        if len(raw) > MAX_JSON_BYTES:
            raise LedgerIntegrityError("JSON payload exceeds 64 MiB limit")
        raw = raw.decode("utf-8")
    elif len(raw.encode("utf-8")) > MAX_JSON_BYTES:
        raise LedgerIntegrityError("JSON payload exceeds 64 MiB limit")

    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise LedgerIntegrityError(f"Duplicate JSON key: {k}")
            out[k] = v
        return out

    def _no_nonfinite(token: str) -> Any:
        raise LedgerIntegrityError(f"Non-finite JSON constant: {token}")

    try:
        return json.loads(raw, object_pairs_hook=_no_dups, parse_constant=_no_nonfinite)
    except LedgerIntegrityError:
        raise
    except (ValueError, UnicodeDecodeError) as exc:
        raise LedgerIntegrityError(f"Invalid JSON: {exc}") from exc


def validate_stable_id(value: str, label: str = "id") -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise LedgerError(f"Invalid {label}: {value!r}")
    return value


def safe_relative_path(name: str) -> str:
    """Validate a workspace-relative POSIX path with no traversal or reserved ledger dirs."""
    if not isinstance(name, str) or not name.strip():
        raise LedgerIntegrityError("Expected nonempty relative path")
    if ":" in name or "\\" in name:
        raise LedgerIntegrityError(f"Unsafe path separator or drive in {name!r}")
    path = PurePosixPath(name)
    if not path.parts or path.is_absolute() or path.as_posix() != name:
        raise LedgerIntegrityError(f"Unsafe relative path: {name!r}")
    if any(p in {".", ".."} or p.rstrip(" .") != p for p in path.parts):
        raise LedgerIntegrityError(f"Path traversal or trailing dot/space not allowed: {name!r}")
    if path.parts[0].casefold() in {".harness", ".metacog"}:
        raise LedgerIntegrityError(f"Protected internal directory in path: {name!r}")
    return name


def assert_no_symlinks(path: Path) -> None:
    """Reject symlinks, junctions, or reparse points anywhere along *path*."""
    abs_path = path.absolute()
    for part in (abs_path, *abs_path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400):
            raise LedgerIntegrityError(f"Symlink/junction/reparse path unsupported: {part}")


def _event_digest(seq: int, kind: str, payload: Mapping[str, Any], previous: str) -> str:
    return sha256_hex(canonical_json([seq, kind, dict(payload), previous]))


@dataclass(frozen=True)
class LedgerEvent:
    seq: int
    kind: str
    payload: dict[str, Any]
    previous: str
    hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "kind": self.kind,
            "payload": self.payload,
            "previous": self.previous,
            "hash": self.hash,
        }


class EvidenceLedger:
    """Append-only, hash-chained SQLite evidence ledger."""

    def __init__(self, path: str | Path = ":memory:", *, project_id: str = "metacog-kernel") -> None:
        self._is_memory = str(path) == ":memory:"
        self.path_str = ":memory:" if self._is_memory else str(Path(path).absolute())
        if not self._is_memory:
            assert_no_symlinks(Path(self.path_str))
        self.project_id = validate_stable_id(project_id, "project_id")
        self._lock = threading.Lock()
        self._mem_conn: sqlite3.Connection | None = None
        if self._is_memory:
            self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._init_schema(self._mem_conn)
        else:
            db_path = Path(self.path_str)
            db_path.parent.mkdir(parents=True, exist_ok=True)
            existed = db_path.exists() and db_path.stat().st_size > 0
            conn = sqlite3.connect(self.path_str, check_same_thread=False)
            try:
                if not existed:
                    self._init_schema(conn)
                else:
                    self._verify_schema_and_read(conn)
            finally:
                conn.close()

    def close(self) -> None:
        with self._lock:
            if self._mem_conn is not None:
                self._mem_conn.close()
                self._mem_conn = None

    def __enter__(self) -> EvidenceLedger:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._is_memory:
                if self._mem_conn is None:
                    raise LedgerError("Ledger is closed")
                conn = self._mem_conn
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
            else:
                assert_no_symlinks(Path(self.path_str))
                conn = sqlite3.connect(self.path_str, check_same_thread=False)
                try:
                    ver = conn.execute("PRAGMA user_version").fetchone()[0]
                    if ver != STORAGE_VERSION:
                        raise LedgerIntegrityError(f"Unsupported ledger storage version: {ver}")
                    conn.execute("BEGIN IMMEDIATE")
                    yield conn
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
                finally:
                    conn.close()

    @contextmanager
    def _readonly(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._is_memory:
                if self._mem_conn is None:
                    raise LedgerError("Ledger is closed")
                yield self._mem_conn
            else:
                assert_no_symlinks(Path(self.path_str))
                conn = sqlite3.connect(self.path_str, check_same_thread=False)
                try:
                    ver = conn.execute("PRAGMA user_version").fetchone()[0]
                    if ver != STORAGE_VERSION:
                        raise LedgerIntegrityError(f"Unsupported ledger storage version: {ver}")
                    yield conn
                finally:
                    conn.close()

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS events(
                seq INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                payload TEXT NOT NULL,
                previous TEXT NOT NULL,
                hash TEXT NOT NULL UNIQUE
            );
            CREATE TRIGGER IF NOT EXISTS preserve_events_update
            BEFORE UPDATE ON events
            BEGIN
                SELECT RAISE(ABORT, 'append-only');
            END;
            CREATE TRIGGER IF NOT EXISTS preserve_events_delete
            BEFORE DELETE ON events
            BEGIN
                SELECT RAISE(ABORT, 'append-only');
            END;
            PRAGMA user_version = {STORAGE_VERSION};
            """
        )
        rows = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        if rows == 0:
            self._append(
                conn,
                "initialized",
                {
                    "project_id": self.project_id,
                    "rule_version": RULE_VERSION,
                    "storage_version": STORAGE_VERSION,
                },
            )
        conn.commit()

    def _append(self, conn: sqlite3.Connection, kind: str, body: Mapping[str, Any]) -> LedgerEvent:
        if kind not in EVENT_KINDS:
            raise LedgerIntegrityError(f"Unsupported event kind: {kind}")
        prev_row = conn.execute("SELECT seq, hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        seq, prev_hash = (prev_row[0] + 1, prev_row[1]) if prev_row else (1, ZERO_HASH)
        payload = dict(body)
        payload["schema_version"] = 1
        payload["at"] = _utc_now()
        payload["actor"] = _current_actor()
        raw = canonical_json(payload)
        hashed = _event_digest(seq, kind, payload, prev_hash)
        conn.execute(
            "INSERT INTO events(seq, kind, payload, previous, hash) VALUES(?,?,?,?,?)",
            (seq, kind, raw, prev_hash, hashed),
        )
        return LedgerEvent(seq=seq, kind=kind, payload=payload, previous=prev_hash, hash=hashed)

    @staticmethod
    def _verify_schema_and_read(conn: sqlite3.Connection) -> list[LedgerEvent]:
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
        if ver != STORAGE_VERSION:
            raise LedgerIntegrityError(f"Unsupported ledger storage version: {ver}")
        qc = conn.execute("PRAGMA quick_check").fetchone()[0]
        if qc != "ok":
            raise LedgerIntegrityError(f"SQLite integrity check failed: {qc}")

        events: list[LedgerEvent] = []
        prev = ZERO_HASH
        rows = conn.execute("SELECT seq, kind, payload, previous, hash FROM events ORDER BY seq").fetchall()
        for seq, kind, raw, before, hashed in rows:
            if seq != len(events) + 1 or before != prev:
                raise LedgerIntegrityError(f"Broken event sequence or hash chain at seq={seq}")
            if kind not in EVENT_KINDS:
                raise LedgerIntegrityError(f"Unsupported event kind in ledger: {kind}")
            if not isinstance(hashed, str) or not _SHA_RE.fullmatch(hashed):
                raise LedgerIntegrityError(f"Invalid event hash format at seq={seq}")
            payload = strict_json_loads(raw)
            if not isinstance(payload, dict) or payload.get("schema_version") != 1:
                raise LedgerIntegrityError(f"Invalid event payload schema at seq={seq}")
            if raw != canonical_json(payload):
                raise LedgerIntegrityError(f"Non-canonical stored event at seq={seq}")
            expected_hash = _event_digest(seq, kind, payload, before)
            if expected_hash != hashed:
                raise LedgerIntegrityError(f"Event digest mismatch at seq={seq}")
            events.append(LedgerEvent(seq=seq, kind=kind, payload=payload, previous=before, hash=hashed))
            prev = hashed

        if not events or events[0].kind != "initialized":
            raise LedgerIntegrityError("Missing genesis 'initialized' event")
        if sum(1 for e in events if e.kind == "initialized") != 1:
            raise LedgerIntegrityError("Multiple genesis 'initialized' events")
        return events

    def read_events(self) -> list[LedgerEvent]:
        """Verify integrity of the entire hash chain and return all events."""
        with self._readonly() as conn:
            return self._verify_schema_and_read(conn)

    def verify_integrity(self) -> dict[str, Any]:
        """Verify the ledger hash chain and return summary metadata."""
        events = self.read_events()
        return {
            "ok": True,
            "event_count": len(events),
            "head_seq": events[-1].seq,
            "head_hash": events[-1].hash,
            "rule_version": RULE_VERSION,
        }

    @staticmethod
    def snapshot_paths(root: Path, target_paths: Sequence[str]) -> dict[str, Any]:
        """Compute deterministic SHA-256 + byte-size manifest for declared workspace paths."""
        root_abs = Path(root).absolute()
        assert_no_symlinks(root_abs)
        seen_casefold: set[str] = set()
        files: dict[str, dict[str, Any]] = {}
        for rel in target_paths:
            safe_relative_path(rel)
            cf = rel.casefold()
            if cf in seen_casefold:
                raise LedgerIntegrityError(f"Case-colliding target path: {rel}")
            seen_casefold.add(cf)
            full = root_abs / rel
            assert_no_symlinks(full)
            if not full.exists():
                files[rel] = {"exists": False, "sha256": None, "size": 0}
            elif full.is_file():
                data = full.read_bytes()
                files[rel] = {"exists": True, "sha256": sha256_hex(data), "size": len(data)}
            else:
                files[rel] = {"exists": True, "is_dir": True, "sha256": None, "size": 0}
        return {
            "files": files,
            "manifest_digest": sha256_hex(canonical_json(files)),
        }

    @staticmethod
    def pending_runs(events: Sequence[LedgerEvent]) -> list[LedgerEvent]:
        """Return run_started events whose side effects remain unconfirmed/pending."""
        settled: set[str] = set()
        for ev in events:
            if ev.kind == "run_reconciled":
                settled.add(ev.payload["run_id"])
            elif ev.kind == "run_invalidated":
                settled.add(ev.payload["run_id"])
            elif ev.kind == "run_finished":
                if not ev.payload.get("effect_unknown", False):
                    settled.add(ev.payload["run_id"])
        return [ev for ev in events if ev.kind == "run_started" and ev.payload["run_id"] not in settled]

    @staticmethod
    def _check_replay(
        events: Sequence[LedgerEvent],
        operation_key: str,
        request_digest: str,
    ) -> LedgerEvent | None:
        validate_stable_id(operation_key, "operation_key")
        matches = [e for e in events if e.payload.get("operation_key") == operation_key]
        if not matches:
            return None
        first = matches[0]
        if first.payload.get("request_digest") != request_digest:
            raise LedgerConflictError(
                f"Idempotency conflict: operation_key={operation_key!r} reused with different inputs"
            )
        return first

    def check_or_replay(
        self,
        operation_key: str,
        request_obj: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Check whether *operation_key* already completed; reject conflicts and pending runs."""
        req_digest = sha256_hex(canonical_json(dict(request_obj)))
        events = self.read_events()
        existing = self._check_replay(events, operation_key, req_digest)
        if existing is not None:
            # Find matching run_finished if this was a run_started
            run_id = existing.payload.get("run_id")
            finished = [
                e for e in events
                if e.kind == "run_finished" and e.payload.get("run_id") == run_id
            ]
            return {
                "replayed": True,
                "seq": existing.seq,
                "run_id": run_id,
                "finished": finished[-1].payload if finished else None,
            }
        pending = self.pending_runs(events)
        if pending:
            raise LedgerPendingError(
                f"Pending/effect-unknown run blocks execution: run_id={pending[-1].payload['run_id']}"
            )
        return None

    def record_run_start(
        self,
        *,
        run_id: str,
        subject: str,
        operation_key: str,
        request_digest: str,
        input_snapshot: Mapping[str, Any] | None = None,
        acceptance_class: str = AcceptanceClass.MACHINE_VERIFIABLE,
    ) -> LedgerEvent:
        validate_stable_id(run_id, "run_id")
        validate_stable_id(operation_key, "operation_key")
        if acceptance_class not in ACCEPTANCE_CLASSES:
            raise LedgerError(f"Unknown acceptance_class: {acceptance_class}")
        with self._transaction() as conn:
            events = self._verify_schema_and_read(conn)
            existing = self._check_replay(events, operation_key, request_digest)
            if existing is not None:
                return existing
            pending = self.pending_runs(events)
            if pending:
                raise LedgerPendingError(
                    f"Pending/effect-unknown run blocks start: run_id={pending[-1].payload['run_id']}"
                )
            return self._append(
                conn,
                "run_started",
                {
                    "run_id": run_id,
                    "subject": subject,
                    "operation_key": operation_key,
                    "request_digest": request_digest,
                    "input_snapshot": dict(input_snapshot) if input_snapshot is not None else None,
                    "acceptance_class": acceptance_class,
                },
            )

    def record_run_finish(
        self,
        *,
        run_id: str,
        subject: str,
        outcome: str,
        passed: bool,
        effect_unknown: bool = False,
        confidence: float = 0.0,
        stopped_reason: str | None = None,
        input_snapshot: Mapping[str, Any] | None = None,
        action_summary: Sequence[Mapping[str, Any]] = (),
    ) -> LedgerEvent:
        validate_stable_id(run_id, "run_id")
        with self._transaction() as conn:
            events = self._verify_schema_and_read(conn)
            if not any(e.kind == "run_started" and e.payload.get("run_id") == run_id for e in events):
                raise LedgerError(f"Unknown run_id for finish: {run_id}")
            if any(e.kind == "run_finished" and e.payload.get("run_id") == run_id for e in events):
                raise LedgerConflictError(f"Run already finished: {run_id}")
            return self._append(
                conn,
                "run_finished",
                {
                    "run_id": run_id,
                    "subject": subject,
                    "outcome": outcome,
                    "passed": bool(passed),
                    "effect_unknown": bool(effect_unknown),
                    "confidence": round(float(confidence), 6),
                    "stopped_reason": stopped_reason,
                    "input_snapshot": dict(input_snapshot) if input_snapshot is not None else None,
                    "action_summary": [dict(a) for a in action_summary],
                },
            )

    def note_run(
        self,
        *,
        run_id: str,
        reason: str,
        operation_key: str,
        reconcile: bool = False,
        confirm_stopped: bool = False,
    ) -> LedgerEvent:
        """Invalidate a failed/stale run or reconcile a pending effect-unknown run."""
        validate_stable_id(run_id, "run_id")
        validate_stable_id(operation_key, "operation_key")
        if not isinstance(reason, str) or not reason.strip():
            raise LedgerError("reason must be a nonempty string")
        kind = "run_reconciled" if reconcile else "run_invalidated"
        req_digest = sha256_hex(canonical_json({"kind": kind, "run_id": run_id, "reason": reason}))
        with self._transaction() as conn:
            events = self._verify_schema_and_read(conn)
            existing = self._check_replay(events, operation_key, req_digest)
            if existing is not None:
                return existing
            if not any(e.kind == "run_started" and e.payload.get("run_id") == run_id for e in events):
                raise LedgerError(f"Unknown run_id: {run_id}")
            if reconcile:
                if not confirm_stopped:
                    raise LedgerError("Explicit operator confirmation (confirm_stopped=True) required to reconcile")
                if not any(e.payload.get("run_id") == run_id for e in self.pending_runs(events)):
                    raise LedgerConflictError(f"Run {run_id} is not pending")
            return self._append(
                conn,
                kind,
                {
                    "run_id": run_id,
                    "reason": reason,
                    "operation_key": operation_key,
                    "request_digest": req_digest,
                    "operator_attestation_only": bool(reconcile),
                },
            )

    def record_human_acceptance(
        self,
        *,
        subject: str,
        run_id: str,
        operator_id: str,
        operation_key: str,
        note: str = "",
    ) -> LedgerEvent:
        """Record explicit human acceptance for human_verifiable or mixed tasks."""
        validate_stable_id(run_id, "run_id")
        validate_stable_id(operator_id, "operator_id")
        validate_stable_id(operation_key, "operation_key")
        req_digest = sha256_hex(
            canonical_json({"kind": "human_accepted", "subject": subject, "run_id": run_id, "operator_id": operator_id})
        )
        with self._transaction() as conn:
            events = self._verify_schema_and_read(conn)
            existing = self._check_replay(events, operation_key, req_digest)
            if existing is not None:
                return existing
            if not any(e.kind == "run_finished" and e.payload.get("run_id") == run_id for e in events):
                raise LedgerError(f"Cannot accept unfinished run: {run_id}")
            return self._append(
                conn,
                "human_accepted",
                {
                    "subject": subject,
                    "run_id": run_id,
                    "operator_id": operator_id,
                    "note": note,
                    "operation_key": operation_key,
                    "request_digest": req_digest,
                },
            )

    def record_candidate(self, candidate: Mapping[str, Any], operation_key: str) -> LedgerEvent:
        """Record an evidence-backed evolution candidate (never auto-promoted)."""
        validate_stable_id(operation_key, "operation_key")
        cid = validate_stable_id(str(candidate.get("candidate_id", "")), "candidate_id")
        run_ids = list(candidate.get("run_ids", ()))
        if not run_ids:
            raise LedgerError("Evolution candidate requires at least one observed run_id")
        req_digest = sha256_hex(canonical_json({"kind": "candidate_recorded", "candidate": dict(candidate)}))
        with self._transaction() as conn:
            events = self._verify_schema_and_read(conn)
            existing = self._check_replay(events, operation_key, req_digest)
            if existing is not None:
                return existing
            if any(
                e.kind == "candidate_recorded" and e.payload.get("candidate", {}).get("candidate_id") == cid
                for e in events
            ):
                raise LedgerConflictError(f"Candidate identity conflict: {cid}")
            finished_ids = {e.payload["run_id"] for e in events if e.kind == "run_finished"}
            missing = set(run_ids) - finished_ids
            if missing:
                raise LedgerError(f"Candidate evidence must resolve to finished runs; missing={sorted(missing)}")
            return self._append(
                conn,
                "candidate_recorded",
                {
                    "candidate": dict(candidate),
                    "disposition": "local_proposal_only",
                    "operation_key": operation_key,
                    "request_digest": req_digest,
                },
            )

    def record_promotion(
        self,
        *,
        candidate_id: str,
        target_scope: str,
        operator_id: str | None,
        human_approved: bool,
        operation_key: str,
        reason: str = "",
    ) -> LedgerEvent:
        validate_stable_id(candidate_id, "candidate_id")
        validate_stable_id(operation_key, "operation_key")
        req_digest = sha256_hex(
            canonical_json({
                "kind": "candidate_promoted",
                "candidate_id": candidate_id,
                "target_scope": target_scope,
                "operator_id": operator_id,
                "human_approved": human_approved,
            })
        )
        with self._transaction() as conn:
            events = self._verify_schema_and_read(conn)
            existing = self._check_replay(events, operation_key, req_digest)
            if existing is not None:
                return existing
            if not any(
                e.kind == "candidate_recorded" and e.payload.get("candidate", {}).get("candidate_id") == candidate_id
                for e in events
            ):
                raise LedgerError(f"Unknown candidate_id: {candidate_id}")
            return self._append(
                conn,
                "candidate_promoted",
                {
                    "candidate_id": candidate_id,
                    "target_scope": target_scope,
                    "operator_id": operator_id,
                    "human_approved": bool(human_approved),
                    "reason": reason,
                    "operation_key": operation_key,
                    "request_digest": req_digest,
                },
            )

    def derive_state(
        self,
        subject: str,
        *,
        acceptance_class: str = AcceptanceClass.MACHINE_VERIFIABLE,
        current_snapshot: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Derive verification & acceptance state purely from ledger evidence."""
        if acceptance_class not in ACCEPTANCE_CLASSES:
            raise LedgerError(f"Unknown acceptance_class: {acceptance_class}")
        events = self.read_events()
        pending = self.pending_runs(events)
        invalidated = {e.payload["run_id"] for e in events if e.kind == "run_invalidated"}
        subject_finishes = [
            e for e in events
            if e.kind == "run_finished"
            and e.payload.get("subject") == subject
            and e.payload.get("run_id") not in invalidated
        ]
        reasons: list[str] = []
        evidence_seqs: list[int] = []
        verification = VerificationState.UNVERIFIED

        if pending:
            verification = VerificationState.BLOCKED
            reasons.append(f"pending_run:{pending[-1].payload['run_id']}")
        elif not subject_finishes:
            reasons.append("no_valid_observed_run")
        else:
            latest = subject_finishes[-1]
            evidence_seqs.append(latest.seq)
            payload = latest.payload
            recorded_snap = payload.get("input_snapshot")
            if payload.get("effect_unknown"):
                verification = VerificationState.UNKNOWN
                reasons.append("effect_unknown_or_timeout")
            elif (
                current_snapshot is not None
                and recorded_snap is not None
                and recorded_snap.get("manifest_digest") != current_snapshot.get("manifest_digest")
            ):
                verification = VerificationState.STALE
                reasons.append("input_snapshot_changed_since_run")
            elif not payload.get("passed"):
                verification = VerificationState.FAILED
                reasons.append("latest_run_failed")
            else:
                verification = VerificationState.PASSED
                reasons.append("latest_run_verified")

        if acceptance_class in {AcceptanceClass.HUMAN_VERIFIABLE, AcceptanceClass.MIXED}:
            if verification == VerificationState.PASSED and subject_finishes:
                latest_run_id = subject_finishes[-1].payload["run_id"]
                accepted = any(
                    e.kind == "human_accepted"
                    and e.payload.get("subject") == subject
                    and e.payload.get("run_id") == latest_run_id
                    for e in events
                )
                acceptance = "human_accepted" if accepted else "human_pending"
            else:
                acceptance = "human_pending"
        else:
            acceptance = "machine_checks_passed" if verification == VerificationState.PASSED else "pending"

        return {
            "subject": subject,
            "acceptance_class": acceptance_class,
            "verification": verification,
            "acceptance": acceptance,
            "reasons": reasons,
            "evidence_event_sequences": evidence_seqs,
            "event_watermark": events[-1].seq,
            "event_head": events[-1].hash,
            "rule_version": RULE_VERSION,
            "pending_run_ids": [e.payload["run_id"] for e in pending],
        }

    def backup(self, target_path: str | Path) -> dict[str, Any]:
        """Export a canonical, hash-verified JSON backup without modifying the ledger."""
        events = [e.to_dict() for e in self.read_events()]
        raw = canonical_json({"backup_format": 1, "events": events}).encode("utf-8")
        if len(raw) > MAX_JSON_BYTES:
            raise LedgerIntegrityError("Backup exceeds 64 MiB limit")
        dest = Path(target_path).absolute()
        assert_no_symlinks(dest)
        if dest.exists():
            if dest.is_file() and dest.read_bytes() == raw:
                return {"outcome": "unchanged", "path": str(dest), "sha256": sha256_hex(raw)}
            raise LedgerConflictError(f"Backup destination already exists with different content: {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("xb") as stream:
            stream.write(raw)
        return {
            "outcome": "backup_created",
            "path": str(dest),
            "sha256": sha256_hex(raw),
            "event_head": events[-1]["hash"],
        }

    @classmethod
    def restore(cls, backup_path: str | Path, dest_path: str | Path) -> dict[str, Any]:
        """Validate backup hashes in memory and restore into a fresh ledger path."""
        src = Path(backup_path).absolute()
        assert_no_symlinks(src)
        data = strict_json_loads(src.read_bytes())
        if not isinstance(data, dict) or set(data) != {"backup_format", "events"}:
            raise LedgerIntegrityError("Invalid backup structure")
        if data["backup_format"] != 1 or not isinstance(data["events"], list) or not data["events"]:
            raise LedgerIntegrityError("Unsupported or empty backup")

        dest = Path(dest_path).absolute()
        assert_no_symlinks(dest)
        if dest.exists():
            raise LedgerConflictError(f"Active ledger cannot be overwritten: {dest}")

        mem = sqlite3.connect(":memory:")
        try:
            mem.execute(
                "CREATE TABLE events(seq INTEGER PRIMARY KEY,kind TEXT,payload TEXT,previous TEXT,hash TEXT UNIQUE)"
            )
            for item in data["events"]:
                if not isinstance(item, dict) or set(item) != {"seq", "kind", "payload", "previous", "hash"}:
                    raise LedgerIntegrityError("Invalid backup event entry")
                mem.execute(
                    "INSERT INTO events VALUES(?,?,?,?,?)",
                    (item["seq"], item["kind"], canonical_json(item["payload"]), item["previous"], item["hash"]),
                )
            mem.execute(f"PRAGMA user_version = {STORAGE_VERSION}")
            verified = cls._verify_schema_and_read(mem)
        finally:
            mem.close()

        dest.parent.mkdir(parents=True, exist_ok=True)
        out = sqlite3.connect(str(dest))
        try:
            out.executescript(
                f"""
                CREATE TABLE events(
                    seq INTEGER PRIMARY KEY,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    previous TEXT NOT NULL,
                    hash TEXT NOT NULL UNIQUE
                );
                PRAGMA user_version = {STORAGE_VERSION};
                """
            )
            for ev in verified:
                out.execute(
                    "INSERT INTO events VALUES(?,?,?,?,?)",
                    (ev.seq, ev.kind, canonical_json(ev.payload), ev.previous, ev.hash),
                )
            out.executescript(
                """
                CREATE TRIGGER preserve_events_update
                BEFORE UPDATE ON events
                BEGIN
                    SELECT RAISE(ABORT, 'append-only');
                END;
                CREATE TRIGGER preserve_events_delete
                BEFORE DELETE ON events
                BEGIN
                    SELECT RAISE(ABORT, 'append-only');
                END;
                """
            )
            out.commit()
        finally:
            out.close()
        return {
            "outcome": "restored_for_inspection",
            "path": str(dest),
            "event_count": len(verified),
            "event_head": verified[-1].hash,
        }
