"""Stage 2: Memory — per-skill MemoryContext, a derived view in memory.sqlite,
rebuildable from log.jsonl with `skillimp memory rebuild` (plan.md §5).

Rejections expire after a TTL; the same finding rejected twice for the same
reason is promoted to `recurring_false_positives` and lasts longer, but never
forever. Match keys are never compacted away; only the list of approved
examples is capped.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from skillimprover.redaction import redact
from skillimprover.models import ApprovedPattern, MemoryContext, RejectedPattern

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rejected_patterns (
    skill_id TEXT NOT NULL,
    hunk_shape TEXT NOT NULL,
    reason TEXT NOT NULL,
    rejected_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approved_patterns (
    skill_id TEXT NOT NULL,
    hunk_shape TEXT NOT NULL,
    reason TEXT NOT NULL,
    approved_at TEXT NOT NULL,
    retracted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS user_notes (skill_id TEXT NOT NULL, note TEXT NOT NULL, added_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS test_baselines (skill_id TEXT NOT NULL, score REAL NOT NULL, at TEXT NOT NULL);
"""

_MAX_APPROVED_EXAMPLES = 50


class MemoryStage:
    """Reads/writes MemoryContext via memory.sqlite. `load()` never
    creates the file — a missing index is "no history," not an error
    (plan.md §5 stage 2) — but any write method creates it on first use,
    the same way a database naturally comes into existence the first
    time something is actually recorded."""

    def __init__(self, memory_db_path: Path, *, rejected_ttl_days: int = 180, recurring_ttl_multiplier: int = 3):
        self._memory_db_path = memory_db_path
        self._ttl = timedelta(days=rejected_ttl_days)
        self._recurring_multiplier = recurring_ttl_multiplier

    def load(self, skill_id: str) -> MemoryContext:
        if not self._memory_db_path.is_file():
            return MemoryContext.empty()

        try:
            connection = sqlite3.connect(str(self._memory_db_path))
        except sqlite3.DatabaseError:
            return MemoryContext.empty(memory_unavailable=True)

        try:
            try:
                connection.execute("PRAGMA schema_version")
                rejected_rows = connection.execute(
                    "SELECT hunk_shape, reason, rejected_at FROM rejected_patterns WHERE skill_id = ?", (skill_id,)
                ).fetchall()
                approved_rows = connection.execute(
                    "SELECT hunk_shape, reason, approved_at, retracted FROM approved_patterns WHERE skill_id = ?",
                    (skill_id,),
                ).fetchall()
            except sqlite3.OperationalError:
                # readable database, but no tables yet (nothing has ever
                # been recorded) — "no history," not corruption.
                return MemoryContext.empty()
        except sqlite3.DatabaseError:
            return MemoryContext.empty(memory_unavailable=True)
        finally:
            connection.close()

        rejected, recurring = self._unexpired(skill_id, rejected_rows)
        return MemoryContext(
            rejected_patterns=rejected,
            approved_patterns=[
                ApprovedPattern(skill_id, *row[:3], retracted=bool(row[3])) for row in approved_rows
            ][-_MAX_APPROVED_EXAMPLES:],
            recurring_false_positives=recurring,
            user_notes=[row[0] for row in self._optional("SELECT note FROM user_notes WHERE skill_id = ?", skill_id)],
            prior_test_baselines=[
                row[0] for row in self._optional("SELECT score FROM test_baselines WHERE skill_id = ?", skill_id)
            ],
        )

    def _unexpired(self, skill_id: str, rows: list) -> tuple[list[RejectedPattern], list[RejectedPattern]]:
        now = datetime.now(timezone.utc)
        times: dict[tuple, int] = {}
        for shape, reason, _at in rows:
            times[(shape, reason)] = times.get((shape, reason), 0) + 1
        rejected, recurring = [], {}
        for shape, reason, at in rows:
            repeated = times[(shape, reason)] >= 2
            lifetime = self._ttl * (self._recurring_multiplier if repeated else 1)
            if now - self._parse(at, now) >= lifetime:
                continue
            pattern = RejectedPattern(skill_id, shape, reason, at)
            rejected.append(pattern)
            if repeated:
                recurring[(shape, reason)] = pattern
        return rejected, list(recurring.values())

    @staticmethod
    def _parse(at: str, fallback: datetime) -> datetime:
        try:
            parsed = datetime.fromisoformat(at)
        except ValueError:
            return fallback  # an unreadable date is treated as fresh, not silently expired
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    def _optional(self, sql: str, skill_id: str) -> list:
        """Tables added later may be absent from an older index."""
        connection = sqlite3.connect(str(self._memory_db_path))
        try:
            return connection.execute(sql, (skill_id,)).fetchall()
        except sqlite3.DatabaseError:
            return []
        finally:
            connection.close()

    def suppressions(self) -> list[tuple[str, str, str, str]]:
        """(skill_id, shape, reason, rejected_at) still in force — `memory audit`."""
        if not self._memory_db_path.is_file():
            return []
        connection = sqlite3.connect(str(self._memory_db_path))
        try:
            ids = [r[0] for r in connection.execute("SELECT DISTINCT skill_id FROM rejected_patterns")]
        except sqlite3.DatabaseError:
            return []
        finally:
            connection.close()
        return [
            (p.skill_id, p.hunk_shape, p.reason, p.rejected_at) for sid in ids for p in self.load(sid).rejected_patterns
        ]

    def record_note(self, skill_id: str, note: str, at: str) -> None:
        self._execute("INSERT INTO user_notes VALUES (?, ?, ?)", (skill_id, note, at))

    def remove_note(self, skill_id: str, note: str) -> None:
        # A note kept before redaction and a removal logged after it are the same note.
        stored = [row[0] for row in self._optional("SELECT note FROM user_notes WHERE skill_id = ?", skill_id)]
        for match in {n for n in stored if redact(n) == redact(note)}:
            self._execute("DELETE FROM user_notes WHERE skill_id = ? AND note = ?", (skill_id, match))

    def record_baseline(self, skill_id: str, score: float, at: str) -> None:
        self._execute("INSERT INTO test_baselines VALUES (?, ?, ?)", (skill_id, score, at))

    def _execute(self, sql: str, params: tuple) -> None:
        connection = self._connect()
        try:
            with connection:
                connection.execute(sql, params)
        finally:
            connection.close()

    def record_rejection(self, skill_id: str, hunk_shape: str, reason: str, rejected_at: str) -> None:
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    "INSERT INTO rejected_patterns (skill_id, hunk_shape, reason, rejected_at) VALUES (?, ?, ?, ?)",
                    (skill_id, hunk_shape, reason, rejected_at),
                )
        finally:
            connection.close()

    def record_approval(self, skill_id: str, hunk_shape: str, reason: str, approved_at: str) -> None:
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    "INSERT INTO approved_patterns (skill_id, hunk_shape, reason, approved_at, retracted) VALUES (?, ?, ?, ?, 0)",
                    (skill_id, hunk_shape, reason, approved_at),
                )
        finally:
            connection.close()

    def retract_approval(self, skill_id: str, hunk_shape: str) -> None:
        """plan.md §5 Memory detail: a later `rolled_back` demotes the
        `approved_patterns` entry that led to it, so a pattern real-world
        use proved bad doesn't keep being recommended. This updates the
        *cache* row in place — the cache is explicitly a disposable,
        rebuildable index (plan.md §5: "rebuildable from the log at any
        time"), unlike the append-only audit log itself, where the
        retraction is recorded as its own new entry, never an edit."""
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    "UPDATE approved_patterns SET retracted = 1 WHERE skill_id = ? AND hunk_shape = ?",
                    (skill_id, hunk_shape),
                )
        finally:
            connection.close()

    def rebuild(self, decisions) -> None:
        """Replaces both pattern tables with the log's decisions (see
        `pipeline/journal.py`). Other tables in this file are left alone."""
        connection = self._connect()
        try:
            with connection:
                connection.execute("DELETE FROM rejected_patterns")
                connection.execute("DELETE FROM approved_patterns")
                connection.execute("DELETE FROM user_notes")
                connection.execute("DELETE FROM test_baselines")
        finally:
            connection.close()
        for kind, skill_id, hunk_shape, reason, at in decisions:
            if kind == "note":
                self.record_note(skill_id, reason, at)
            elif kind == "note_removed":
                self.remove_note(skill_id, reason)
            elif kind == "baseline":
                self.record_baseline(skill_id, float(reason), at)
            elif kind == "rejected":
                self.record_rejection(skill_id, hunk_shape, reason, at)
            elif kind == "approved":
                self.record_approval(skill_id, hunk_shape, reason, at)
            else:
                self.retract_approval(skill_id, hunk_shape)

    def _connect(self) -> sqlite3.Connection:
        self._memory_db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self._memory_db_path))
        connection.executescript(_SCHEMA)
        return connection
