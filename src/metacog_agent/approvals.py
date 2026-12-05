"""Optional single-use, exact-action approvals using a trusted SQLite ledger.

The authority to *issue* a grant must reside in an authenticated operator
service, not in the agent/planner or a tool's own Python process. The ledger
cannot authenticate the real-world person who calls ``issue``: integrate an
external identity and policy boundary before enabling high-impact actions.
"""
from __future__ import annotations

import hashlib
import json
import math
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .guardrail import ApprovalRequest

__all__ = ["ApprovalLedger", "BoundApproval"]


def _nonempty(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError(f"{name} must be a nonempty bounded string")
    return value


def _fingerprint(request: ApprovalRequest) -> str:
    if not isinstance(request, ApprovalRequest):
        raise ValueError("expected an ApprovalRequest")
    if (type(request.dry_run) is not bool or type(request.confidence) not in (int, float)
            or type(request.risk_score) not in (int, float)
            or not math.isfinite(request.confidence) or not 0 <= request.confidence <= 1
            or not math.isfinite(request.risk_score) or not 0 <= request.risk_score <= 1):
        raise ValueError("invalid approval request")
    doc = {
        "tool": _nonempty(request.tool, "tool"),
        "args": request.args,
        "risk": request.risk.value,
        "risk_score": request.risk_score,
        "confidence": request.confidence,
        "goal": request.goal,
        "dry_run": request.dry_run,
    }
    try:
        encoded = json.dumps(doc, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("approval arguments must be finite JSON values") from exc
    if len(encoded) > 256_000:
        raise ValueError("approval arguments exceed the size limit")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class BoundApproval:
    """Approver callback bound to one actor and one opaque grant token."""

    ledger: "ApprovalLedger"
    actor: str
    token: str = field(repr=False)

    def __call__(self, request: ApprovalRequest) -> bool:
        return self.ledger.consume(self.actor, self.token, request)


class ApprovalLedger:
    """Durable single-use approvals, bound to an exact action and actor.

    A grant is consumed atomically *before* execution, even if the tool fails.
    No plaintext token, request parameters or private payload is persisted.
    This is an optional operator-owned control, not a sandbox or an identity
    provider. Use an external authentication/approval UI to call ``issue``.
    """

    def __init__(self, path: str | Path, *, clock: Callable[[], float] | None = None):
        if str(path) == ":memory:":
            # In-memory is supported for isolated tests but not multi-process approval.
            self.path = ":memory:"
        else:
            self.path = str(path)
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock if clock is not None else time.time
        if not callable(self._clock):
            raise ValueError("clock must be callable")
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, timeout=20.0, check_same_thread=False)
        with self._db:
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS approval_grants (
                    token_hash TEXT PRIMARY KEY, actor TEXT NOT NULL,
                    action_fingerprint TEXT NOT NULL, issued_at REAL NOT NULL,
                    expires_at REAL NOT NULL, consumed_at REAL
                )
            """)

    def _now(self) -> float:
        value = self._clock()
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("invalid approval clock")
        return float(value)

    def issue(self, actor: str, request: ApprovalRequest, *, ttl_seconds: float = 120.0) -> str:
        """Operator-only issuance; return the one-time opaque grant to the owner."""
        _nonempty(actor, "actor")
        if (type(ttl_seconds) not in (int, float) or not math.isfinite(ttl_seconds)
                or not 0 < ttl_seconds <= 3600):
            raise ValueError("approval TTL must be in (0,3600] seconds")
        digest = _fingerprint(request)
        now = self._now()
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        with self._lock:
            with self._db:
                self._db.execute(
                    "INSERT INTO approval_grants VALUES (?, ?, ?, ?, ?, NULL)",
                    (token_hash, actor, digest, now, now + ttl_seconds),
                )
        return token

    def bind(self, actor: str, token: str) -> BoundApproval:
        """Install via ``Guardrail(approver=ledger.bind(actor, token))``."""
        _nonempty(actor, "actor")
        _nonempty(token, "token")
        return BoundApproval(self, actor, token)

    def consume(self, actor: str, token: str, request: ApprovalRequest) -> bool:
        """Compare-and-consume atomically; mismatches and replay fail closed."""
        try:
            _nonempty(actor, "actor")
            _nonempty(token, "token")
            digest = _fingerprint(request)
            now = self._now()
            token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        except (TypeError, ValueError, AttributeError):
            return False
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._db.execute(
                    "UPDATE approval_grants SET consumed_at=? "
                    "WHERE token_hash=? AND actor=? AND action_fingerprint=? "
                    "AND consumed_at IS NULL AND issued_at<=? AND expires_at>?",
                    (now, token_hash, actor, digest, now, now),
                )
                self._db.commit()
                return cursor.rowcount == 1
            except BaseException:
                self._db.rollback()
                raise

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def __enter__(self) -> "ApprovalLedger":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()
