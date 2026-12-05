"""Dual memory: episodic experience (SQLite) plus a semantic policy store.

Two things are remembered, for two different reasons:

* **Episodes** — what happened on one run (goal, outcome, steps, reward). They
  are recalled by similarity so the planner can warm-start a familiar task.
* **Lessons** — distilled rules ("when a named file is missing, locate it
  first") with a weight that rises on reinforcement and falls with disuse.

Recall uses TF-IDF cosine similarity over a sparse token bag, blended with
recency and outcome prior. The scoring formula is documented in the README and
implemented in :meth:`MemoryStore.recall_episodes`.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from .models import ActionRecord, Episode, Lesson, Outcome, utcnow

__all__ = [
    "MemoryStore",
    "derive_lessons",
    "tokenize",
    "term_counts",
]

SCHEMA_VERSION = 1

_STOPWORDS = {
    "a", "an", "the", "and", "or", "but", "if", "then", "than", "so", "to", "of",
    "in", "on", "at", "for", "with", "from", "by", "as", "is", "are", "was",
    "were", "be", "been", "being", "it", "its", "this", "that", "these", "those",
    "i", "we", "you", "they", "he", "she", "my", "our", "your", "their", "me",
    "us", "them", "do", "does", "did", "can", "will", "would", "should", "could",
    "please", "into", "about", "all", "any", "some", "not", "no", "yes",
}

_TOKEN_RE = re.compile(r"[0-9a-zA-Z가-힣_]+")


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def tokenize(text: str) -> list[str]:
    """Lowercase, split, drop stopwords and crudely singularise."""
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall((text or "").lower()):
        if raw in _STOPWORDS or len(raw) <= 1:
            continue
        tokens.append(_stem(raw))
    return tokens


def term_counts(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for token in tokenize(text):
        counts[token] = counts.get(token, 0) + 1
    return counts


def _idf(documents: Sequence[dict[str, int]]) -> dict[str, float]:
    total = len(documents) or 1
    document_frequency: dict[str, int] = {}
    for document in documents:
        for token in document:
            document_frequency[token] = document_frequency.get(token, 0) + 1
    return {
        token: math.log((total + 1) / (frequency + 1)) + 1.0
        for token, frequency in document_frequency.items()
    }


def _weighted_vector(counts: dict[str, int], idf: dict[str, float]) -> dict[str, float]:
    return {token: (1.0 + math.log(count)) * idf.get(token, 1.0) for token, count in counts.items()}


def cosine_similarity(a: dict[str, float], b: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    shared = set(a) & set(b)
    numerator = sum(a[token] * b[token] for token in shared)
    if numerator == 0.0:
        return 0.0
    norm_a = math.sqrt(sum(value * value for value in a.values()))
    norm_b = math.sqrt(sum(value * value for value in b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return numerator / (norm_a * norm_b)


def _age_days(timestamp: str) -> float:
    try:
        moment = datetime.fromisoformat(timestamp)
    except ValueError:
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - moment
    return max(0.0, delta.total_seconds() / 86_400.0)


@dataclass
class RecallWeights:
    """Weights of the recall blend. Exposed so experiments can retune them."""

    similarity: float = 0.60
    recency: float = 0.20
    outcome: float = 0.10
    weight: float = 0.10
    halflife_days: float = 30.0

    def score(self, similarity: float, timestamp: str, prior: float) -> float:
        recency = 0.5 ** (_age_days(timestamp) / self.halflife_days)
        return (
            self.similarity * similarity
            + self.recency * recency
            + self.outcome * prior
            + self.weight * prior
        )


class MemoryStore:
    """SQLite-backed semantic + episodic memory shared by every run."""

    def __init__(self, path: str | Path = ":memory:", *, weights: RecallWeights | None = None) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, timeout=20.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.weights = weights or RecallWeights()
        self._ensure_schema()

    def causal_graph(self):
        """Open a caller-owned graph alongside a file-backed memory store.

        Closes independently. For in-memory stores the returned graph has its
        own lifetime; keep it open while inspecting the captured evidence.
        """
        from .causal import TemporalCausalGraph
        return TemporalCausalGraph(self.path)

    # ------------------------------------------------------------------ #
    # storage
    # ------------------------------------------------------------------ #
    def _ensure_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS schema_info (version INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS episodes (
                id TEXT PRIMARY KEY,
                goal TEXT NOT NULL,
                intent TEXT NOT NULL,
                outcome TEXT NOT NULL,
                reward REAL NOT NULL,
                confidence REAL NOT NULL,
                created_at TEXT NOT NULL,
                tokens TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS lessons (
                key TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                trigger TEXT NOT NULL,
                weight REAL NOT NULL,
                successes INTEGER NOT NULL,
                failures INTEGER NOT NULL,
                last_seen TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_episodes_created ON episodes(created_at);
            CREATE INDEX IF NOT EXISTS idx_lessons_kind ON lessons(kind);
            """
        )
        # A second process may initialise the same SQLite file concurrently:
        # reserve a writer before inspecting the unkeyed version row.
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            rows = self._conn.execute("SELECT version FROM schema_info").fetchall()
            if not rows:
                self._conn.execute("INSERT INTO schema_info(version) VALUES (?)", (SCHEMA_VERSION,))
            elif len(rows) != 1 or rows[0]["version"] != SCHEMA_VERSION:
                raise RuntimeError("unsupported or inconsistent memory schema version")
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "MemoryStore":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # writes
    # ------------------------------------------------------------------ #
    def add_episode(self, episode: Episode) -> Episode:
        """Persist an immutable run ID; serialized even with shared connections."""
        with self._lock:
            if not episode.tokens:
                step_tools = " ".join(str(step.get("tool", "")) for step in episode.steps)
                episode.tokens = term_counts(f"{episode.goal} {episode.intent} {step_tools} {' '.join(episode.tags)}")
            payload = json.dumps(episode.to_dict(), ensure_ascii=False)
            self._conn.execute(
                """
                INSERT INTO episodes
                    (id, goal, intent, outcome, reward, confidence, created_at, tokens, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (episode.id, episode.goal, episode.intent, episode.outcome.value,
                 episode.reward, episode.confidence, episode.created_at,
                 json.dumps(episode.tokens), payload),
            )
            self._conn.commit()
        return episode

    def upsert_lesson(self, lesson: Lesson) -> Lesson:
        """Merge evidence inside a reserved SQLite write transaction.

        A read followed by a write without BEGIN IMMEDIATE can lose successes
        across independent processes even when every individual UPDATE commits.
        """
        if not isinstance(lesson, Lesson) or not isinstance(lesson.key, str) or not lesson.key.strip():
            raise ValueError("lesson requires a nonempty key")
        if (isinstance(lesson.weight, bool) or not isinstance(lesson.weight, (float, int))
                or not math.isfinite(lesson.weight) or not 0 <= lesson.weight <= 1):
            raise ValueError("lesson weight must be finite and in [0,1]")
        if (type(lesson.successes) is not int or lesson.successes < 0
                or type(lesson.failures) is not int or lesson.failures < 0):
            raise ValueError("lesson evidence counts must be nonnegative integers")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self.get_lesson(lesson.key)
                if existing is None:
                    merged = lesson
                else:
                    successes = existing.successes + lesson.successes
                    failures = existing.failures + lesson.failures
                    evidence = successes + failures
                    target = (successes / evidence) if evidence else lesson.weight
                    merged = Lesson(
                        key=existing.key,
                        kind=existing.kind,
                        trigger=existing.trigger,
                        advice=lesson.advice if len(lesson.advice) > len(existing.advice) else existing.advice,
                        weight=round(existing.weight + 0.4 * (target - existing.weight), 4),
                        successes=successes,
                        failures=failures,
                        last_seen=lesson.last_seen,
                        tags=sorted(set(existing.tags) | set(lesson.tags)),
                        payload={**existing.payload, **lesson.payload},
                    )
                self._conn.execute(
                    """
                    INSERT INTO lessons
                        (key, kind, trigger, weight, successes, failures, last_seen, payload)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        kind=excluded.kind, trigger=excluded.trigger, weight=excluded.weight,
                        successes=excluded.successes, failures=excluded.failures,
                        last_seen=excluded.last_seen, payload=excluded.payload
                    """,
                    (merged.key, merged.kind, merged.trigger, merged.weight, merged.successes,
                     merged.failures, merged.last_seen,
                     json.dumps(merged.to_dict(), ensure_ascii=False, allow_nan=False)),
                )
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
            return merged

    def reinforce(self, key: str, success: bool, amount: float = 0.2) -> Lesson | None:
        """Atomically adjust the evidence count and weight of an existing lesson."""
        if type(success) is not bool:
            raise ValueError("reinforcement success must be a boolean")
        if (type(amount) not in (int, float) or not math.isfinite(amount) or amount < 0):
            raise ValueError("reinforcement amount must be finite and nonnegative")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                lesson = self.get_lesson(key)
                if lesson is None:
                    self._conn.rollback()
                    return None
                if success:
                    lesson.successes += 1
                    lesson.weight = min(1.0, lesson.weight + amount)
                else:
                    lesson.failures += 1
                    lesson.weight = max(0.0, lesson.weight - amount)
                lesson.last_seen = utcnow()
                self._conn.execute(
                    "UPDATE lessons SET weight=?, successes=?, failures=?, last_seen=?, payload=? WHERE key=?",
                    (lesson.weight, lesson.successes, lesson.failures, lesson.last_seen,
                     json.dumps(lesson.to_dict(), ensure_ascii=False, allow_nan=False), key),
                )
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
            return lesson

    def decay(self, halflife_days: float = 30.0) -> int:
        """Apply bounded, atomic exponential forgetting across the complete store."""
        if (type(halflife_days) not in (int, float)
                or not math.isfinite(halflife_days) or halflife_days <= 0):
            raise ValueError("halflife_days must be finite and positive")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                touched = 0
                # Scan the *entire* store in bounded keyset pages, instead
                # of silently applying only the display API's first 200 rows.
                cursor_key = ""
                while True:
                    rows = self._conn.execute(
                        "SELECT key, payload FROM lessons WHERE key > ? ORDER BY key LIMIT 256",
                        (cursor_key,),
                    ).fetchall()
                    if not rows:
                        break
                    for row in rows:
                        lesson = Lesson.from_dict(json.loads(row["payload"]))
                        factor = 0.5 ** (_age_days(lesson.last_seen) / halflife_days)
                        new_weight = round(lesson.weight * factor, 4)
                        if new_weight < lesson.weight:
                            self._conn.execute(
                                "UPDATE lessons SET weight=?, payload=? WHERE key=?",
                                (new_weight, json.dumps({**lesson.to_dict(), "weight": new_weight}, ensure_ascii=False), lesson.key),
                            )
                            touched += 1
                    cursor_key = rows[-1]["key"]
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
            return touched

    def forget(self, min_weight: float = 0.05) -> int:
        """Delete obsolete lessons under a bounded threshold."""
        if (type(min_weight) not in (int, float) or not math.isfinite(min_weight)
                or not 0 <= min_weight <= 1):
            raise ValueError("min_weight must be finite and in [0,1]")
        with self._lock:
            cursor = self._conn.execute("DELETE FROM lessons WHERE weight < ?", (min_weight,))
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def clear(self) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM episodes")
                self._conn.execute("DELETE FROM lessons")
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    # ------------------------------------------------------------------ #
    # reads
    # ------------------------------------------------------------------ #
    def get_episode(self, episode_id: str) -> Episode | None:
        with self._lock:
            row = self._conn.execute("SELECT payload FROM episodes WHERE id=?", (episode_id,)).fetchone()
            return Episode.from_dict(json.loads(row["payload"])) if row else None

    def get_lesson(self, key: str) -> Lesson | None:
        with self._lock:
            row = self._conn.execute("SELECT payload FROM lessons WHERE key=?", (key,)).fetchone()
            return Lesson.from_dict(json.loads(row["payload"])) if row else None

    def episodes(self, limit: int = 50) -> list[Episode]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload FROM episodes ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [Episode.from_dict(json.loads(row["payload"])) for row in rows]

    def lessons(self, kind: str | None = None, limit: int = 200) -> list[Lesson]:
        with self._lock:
            if kind:
                rows = self._conn.execute(
                    "SELECT payload FROM lessons WHERE kind=? ORDER BY weight DESC LIMIT ?", (kind, limit)
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT payload FROM lessons ORDER BY weight DESC LIMIT ?", (limit,)
                ).fetchall()
            return [Lesson.from_dict(json.loads(row["payload"])) for row in rows]

    def _corpus_vectors(self) -> tuple[list[tuple[dict[str, int], Any]], dict[str, float]]:
        episodes = self.episodes(limit=500)
        lessons = self.lessons(limit=500)
        documents: list[tuple[dict[str, int], Any]] = [(episode.tokens, episode) for episode in episodes]
        for lesson in lessons:
            documents.append((lesson.payload.get("tokens") or term_counts(f"{lesson.trigger} {lesson.advice}"), lesson))
        idf = _idf([tokens for tokens, _ in documents])
        return documents, idf

    def recall_episodes(
        self, query: str, k: int = 4, *, min_score: float = 0.0, require_overlap: bool = False
    ) -> list[tuple[Episode, float]]:
        """Top-k episodes by blended similarity / recency / outcome score.

        The blend adds recency and reward terms that do not depend on the
        query, so an episode with *zero* lexical overlap still scores ~0.4.
        ``require_overlap=True`` drops such episodes: they carry no evidence
        about this goal and must not calibrate decisions about it.
        """
        episodes = self.episodes(limit=500)
        if not episodes:
            return []
        documents = [episode.tokens or term_counts(episode.goal) for episode in episodes]
        idf = _idf(documents)
        query_vector = _weighted_vector(term_counts(query), idf)
        scored: list[tuple[Episode, float]] = []
        for episode, tokens in zip(episodes, documents):
            similarity = cosine_similarity(query_vector, _weighted_vector(tokens, idf))
            if require_overlap and similarity <= 0.0:
                continue
            score = self.weights.score(similarity, episode.created_at, episode.reward)
            if score >= min_score:
                scored.append((episode, round(score, 4)))
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored[:k]

    def recall_lessons(
        self, query: str, k: int = 6, *, kinds: Iterable[str] | None = None, min_score: float = 0.0
    ) -> list[tuple[Lesson, float]]:
        """Top-k lessons by similarity, recency and learned weight."""
        candidates = [lesson for lesson in self.lessons(limit=500)]
        if kinds:
            allowed = set(kinds)
            candidates = [lesson for lesson in candidates if lesson.kind in allowed]
        if not candidates:
            return []
        documents = [term_counts(f"{lesson.trigger} {lesson.advice}") for lesson in candidates]
        idf = _idf(documents)
        query_vector = _weighted_vector(term_counts(query), idf)
        scored: list[tuple[Lesson, float]] = []
        for lesson, tokens in zip(candidates, documents):
            similarity = cosine_similarity(query_vector, _weighted_vector(tokens, idf))
            score = self.weights.score(similarity, lesson.last_seen, lesson.weight)
            if score >= min_score:
                scored.append((lesson, round(score, 4)))
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored[:k]

    # ------------------------------------------------------------------ #
    # introspection
    # ------------------------------------------------------------------ #
    def stats(self) -> dict[str, Any]:
        episodes = self.episodes(limit=1000)
        lessons = self.lessons(limit=1000)
        successes = sum(1 for episode in episodes if episode.outcome is Outcome.SUCCESS)
        tool_usage: dict[str, int] = {}
        for episode in episodes:
            for step in episode.steps:
                tool = str(step.get("tool", ""))
                tool_usage[tool] = tool_usage.get(tool, 0) + 1
        return {
            "database": self.path,
            "episodes": len(episodes),
            "lessons": len(lessons),
            "policies": sum(1 for lesson in lessons if lesson.kind == "policy"),
            "skills": sum(1 for lesson in lessons if lesson.kind == "skill"),
            "success_rate": round(successes / len(episodes), 3) if episodes else 0.0,
            "avg_reward": round(sum(e.reward for e in episodes) / len(episodes), 3) if episodes else 0.0,
            "avg_confidence": round(sum(e.confidence for e in episodes) / len(episodes), 3) if episodes else 0.0,
            "avg_lesson_weight": round(sum(l.weight for l in lessons) / len(lessons), 3) if lessons else 0.0,
            "tool_usage": dict(sorted(tool_usage.items(), key=lambda kv: kv[1], reverse=True)),
        }

    def export(self) -> dict[str, Any]:
        return {
            "version": SCHEMA_VERSION,
            "exported_at": utcnow(),
            "episodes": [episode.to_dict() for episode in self.episodes(limit=1000)],
            "lessons": [lesson.to_dict() for lesson in self.lessons(kind=None, limit=1000)],
        }

    def export_markdown(self) -> str:
        stats = self.stats()
        lines = [
            "# Metacog memory report",
            "",
            f"* database: `{stats['database']}`",
            f"* episodes: **{stats['episodes']}**  (success rate {stats['success_rate']:.0%})",
            f"* lessons: **{stats['lessons']}**  ({stats['policies']} policies, {stats['skills']} skills)",
            f"* average lesson weight: {stats['avg_lesson_weight']}",
            "",
            "## Lessons",
            "",
            "| key | kind | weight | evidence | advice |",
            "| --- | --- | --- | --- | --- |",
        ]
        for lesson in self.lessons(limit=50):
            lines.append(
                f"| `{lesson.key}` | {lesson.kind} | {lesson.weight:.2f} | "
                f"{lesson.successes}/{lesson.failures} | {lesson.advice[:90]} |"
            )
        lines.append("")
        lines.append("## Recent episodes")
        lines.append("")
        lines.append("| id | goal | outcome | reward | steps |")
        lines.append("| --- | --- | --- | --- | --- |")
        for episode in self.episodes(limit=20):
            lines.append(
                f"| `{episode.id}` | {episode.goal[:60]} | {episode.outcome.value} | "
                f"{episode.reward:.2f} | {len(episode.steps)} |"
            )
        return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# lesson extraction (the "self-evolution" step)
# --------------------------------------------------------------------------- #
def _error_pattern(path: str) -> str:
    stem = Path(path).stem if path else "file"
    for separator in ("_", "-", "."):
        stem = stem.split(separator)[0]
    return f"{stem}*" if stem else "*"


def derive_lessons(
    goal: str,
    intent: str,
    actions: Sequence[ActionRecord],
    critique: Any,
    *,
    success: bool,
) -> list[Lesson]:
    """Distil reusable policies and skills from one attempt.

    A lesson is only useful if it changes a future plan, so every rule here
    records a machine-readable payload that :class:`HeuristicPlanner` can apply.
    """
    lessons: list[Lesson] = []
    now = utcnow()
    steps_tools = [record.step.tool for record in actions if record.ok]

    for record in actions:
        if record.denied:
            lessons.append(
                Lesson(
                    key=f"policy:approval:{record.step.tool}",
                    kind="policy",
                    trigger=f"{intent} {record.step.tool} approval safety {goal}",
                    advice=(
                        f"`{record.step.tool}` is gated: prepare a read-only plan, explain the exact "
                        f"change, and request approval before calling it."
                    ),
                    weight=0.7,
                    successes=1,
                    last_seen=now,
                    tags=["policy", intent, "safety"],
                    payload={"intent": intent, "requires_approval": True, "tool": record.step.tool},
                )
            )
            continue

        if record.ok:
            continue

        error = (record.error or "").lower()
        if "no such file" in error or "not found" in error:
            target = str(record.step.args.get("path", ""))
            pattern = _error_pattern(target)
            lessons.append(
                Lesson(
                    key=f"policy:resolve-missing:{record.step.tool}",
                    kind="policy",
                    trigger=f"missing file path {target} {intent} {goal}",
                    advice=(
                        f"When a requested path does not exist, locate it with `list_files(pattern='{pattern}')` "
                        f"before reading, instead of trusting the path in the goal."
                    ),
                    weight=0.68,
                    successes=1,
                    last_seen=now,
                    tags=["policy", intent, "path-resolution"],
                    payload={
                        "intent": intent,
                        "resolve_basename": True,
                        "pattern": pattern,
                        "failed_tool": record.step.tool,
                    },
                )
            )
        elif "escapes the sandbox" in error or "disabled" in error or "read-only" in error:
            lessons.append(
                Lesson(
                    key="policy:sandbox-boundary",
                    kind="policy",
                    trigger=f"sandbox boundary {record.step.tool} {goal}",
                    advice=(
                        "Stay inside the workspace root: paths are resolved against the sandbox and a "
                        "refusal means the plan, not the boundary, has to change."
                    ),
                    weight=0.6,
                    successes=1,
                    last_seen=now,
                    tags=["policy", "safety"],
                    payload={"intent": intent, "stay_in_sandbox": True},
                )
            )
        else:
            lessons.append(
                Lesson(
                    key=f"policy:precondition:{record.step.tool}",
                    kind="policy",
                    trigger=f"tool failure {record.step.tool} {intent} {goal}",
                    advice=(
                        f"`{record.step.tool}` failed ({record.error}); verify its preconditions with a "
                        f"read-only step before calling it again."
                    ),
                    weight=0.5,
                    successes=1,
                    last_seen=now,
                    tags=["policy", intent, "precondition"],
                    payload={"intent": intent, "failed_tool": record.step.tool, "verify_first": True},
                )
            )

    if success and steps_tools:
        chain = ">".join(steps_tools)
        lessons.append(
            Lesson(
                key=f"skill:{intent}:{chain}",
                kind="skill",
                trigger=f"{intent} {' '.join(steps_tools)} {goal}",
                advice=f"Working tool sequence for '{intent}' tasks: {' -> '.join(steps_tools)}.",
                weight=0.62,
                successes=1,
                last_seen=now,
                tags=["skill", intent],
                payload={"intent": intent, "steps": steps_tools},
            )
        )
        failed_before = any(not record.ok and not record.denied for record in actions)
        if failed_before:
            lessons.append(
                Lesson(
                    key=f"skill:recovery:{intent}",
                    kind="skill",
                    trigger=f"recovery after failure {intent} {goal}",
                    advice=(
                        f"'{intent}' tasks recover reliably by discovering the file name first, then "
                        f"reading -> analysing -> writing."
                    ),
                    weight=0.75,
                    successes=1,
                    last_seen=now,
                    tags=["skill", intent, "recovery"],
                    payload={"intent": intent, "steps": steps_tools, "recovery": True},
                )
            )

    if not success and critique is not None:
        failed_criteria = getattr(critique, "failed_criteria", None) or []
        if failed_criteria:
            lessons.append(
                Lesson(
                    key=f"policy:verification:{intent}",
                    kind="policy",
                    trigger=f"verification criteria unmet {intent} {goal}",
                    advice=(
                        "Check the success criteria before finishing: a written file is not a finished "
                        "task unless the criteria that define it are satisfied."
                    ),
                    weight=0.45,
                    successes=1,
                    last_seen=now,
                    tags=["policy", intent, "verification"],
                    payload={"intent": intent, "verify_criteria": True},
                )
            )
    return lessons
