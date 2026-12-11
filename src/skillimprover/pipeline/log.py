"""Stage 10: Log — append-only, hash+MAC-chained JSONL audit log
(forged-append resistance via a local HMAC signing key kept outside the
project tree), markdown changelog, memory.sqlite/knowledge.sqlite
write-back, apply_unconfirmed and ephemeral_upload_pending reconciliation
sweeps (plan.md §5 stage 10, §6).

This module does the chaining, signing, verification and the
`apply_unconfirmed` sweep. What gets appended beyond Apply's own entries,
and the changelog built from them, are in `journal.py`. There is no
`ephemeral_upload_pending` sweep because the test harness uploads nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from skillimprover import signing
from skillimprover.locks import FileLock

_GENESIS_HASH = "0" * 64


@dataclass(frozen=True)
class LogVerifyResult:
    ok: bool
    broken_at: int | None = None
    reason: str | None = None
    entry_count: int = 0


class AuditLog:
    """Append-only JSONL at `log_path`, hash-chained *and* HMAC-signed
    (plan.md §6's C1 fix): `hash` catches rewriting an existing entry;
    `mac`, keyed by a local secret the sandbox can't reach, catches a
    forged append that would otherwise have a perfectly valid hash
    chain. Nothing about *what* an entry means lives here — the caller
    assembles the entry's fields; this class only chains and signs them."""

    def __init__(self, log_path: Path, hashtail_path: Path, signing_key: bytes, *, anchor_path: Path | None = None):
        self._log_path = log_path
        self._hashtail_path = hashtail_path
        self._signing_key = signing_key
        # The hashtail is committed to git for people to compare; a clone gets it
        # without the log. Missing entries are judged against this machine's copy.
        self._anchor_path = anchor_path or hashtail_path

    @property
    def state_dir(self) -> Path:
        return self._log_path.parent

    def append(self, fields: dict) -> dict:
        # Reading the tail hash and appending must be one step, or two
        # processes (a manual run and a monitor run) would fork the chain.
        with self._lock():
            prev_hash = self._last_hash()
            entry = {**fields, "prev_hash": prev_hash}
            entry_hash = self._compute_hash(prev_hash, entry)
            entry["hash"] = entry_hash
            entry["mac"] = signing.sign(self._signing_key, entry_hash)
            self._append_line(entry)
            self._write_hashtail(entry_hash)
        return entry

    def read_all(self) -> list[dict]:
        if not self._log_path.is_file():
            return []
        with self._lock(), self._log_path.open(encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def verify(self) -> LogVerifyResult:
        try:
            entries = self.read_all()
        except ValueError:
            return LogVerifyResult(ok=False, broken_at=0, reason="a line is not valid JSON")
        return self._verify_entries(entries)

    def _verify_entries(self, entries: list[dict]) -> LogVerifyResult:
        if self._tail_disagrees(self._read_anchor(), entries[-1] if entries else None):
            reason = f"entries were removed (compare {self._anchor_path}; delete it to start over)"
            return LogVerifyResult(ok=False, broken_at=len(entries), reason=reason, entry_count=len(entries))
        prev_hash = _GENESIS_HASH
        for index, entry in enumerate(entries):
            if entry.get("prev_hash") != prev_hash:
                return LogVerifyResult(ok=False, broken_at=index, reason="hash chain broken", entry_count=len(entries))
            stripped = {k: v for k, v in entry.items() if k not in ("hash", "mac")}
            expected_hash = self._compute_hash(prev_hash, stripped)
            if expected_hash != entry.get("hash"):
                return LogVerifyResult(ok=False, broken_at=index, reason="hash mismatch (rewritten entry)", entry_count=len(entries))
            if not signing.verify(self._signing_key, entry["hash"], entry.get("mac", "")):
                return LogVerifyResult(
                    ok=False, broken_at=index, reason="MAC mismatch (forged or unsigned entry)", entry_count=len(entries)
                )
            prev_hash = entry["hash"]
        return LogVerifyResult(ok=True, entry_count=len(entries))

    def find_unconfirmed_applies(self) -> list[dict]:
        """plan.md §5 stage 10: "a pending entry from stage 8 with no
        matching applied/failed follow-up ... surfaced ... for human
        reconciliation" — a process that died between the pending
        write and the confirmation write."""
        entries = self.read_all()
        pending: dict[str, dict] = {}
        for entry in entries:
            change_id = entry.get("change_id")
            if entry.get("state") == "applied" and entry.get("apply_phase") == "pending":
                pending[change_id] = entry
            elif change_id in pending and entry.get("apply_phase") in ("confirmed", None):
                pending.pop(change_id, None)
            elif change_id in pending and entry.get("state") == "failed":
                pending.pop(change_id, None)
        return list(pending.values())

    def rewrite(self, clean: Callable[[dict], dict], *, record: dict) -> int | None:
        """The one exception to append-only, for removing something that must not
        have been kept. The chain has to be intact first, so this cannot be used
        to sign a forged entry, and it ends by saying that it happened. Returns
        how many entries changed, or None if the log is not trusted."""
        if not self._log_path.is_file():
            return 0 if self.verify().ok else None
        with self._lock():  # what is checked is what gets signed again
            try:
                with self._log_path.open(encoding="utf-8") as handle:
                    entries = [json.loads(line) for line in handle if line.strip()]
            except ValueError:
                return None
            if not self._verify_entries(entries).ok:
                return None
            old_tail = entries[-1]["hash"] if entries else _GENESIS_HASH
            prev_hash, changed, lines = _GENESIS_HASH, 0, []
            for entry in entries:
                body = {k: v for k, v in entry.items() if k not in ("hash", "mac", "prev_hash")}
                cleaned = clean(dict(body))
                changed += cleaned != body
                cleaned["prev_hash"] = prev_hash
                prev_hash = self._compute_hash(prev_hash, cleaned)
                cleaned["hash"], cleaned["mac"] = prev_hash, signing.sign(self._signing_key, prev_hash)
                lines.append(json.dumps(cleaned, sort_keys=True) + "\n")
            temp_path = self._log_path.with_name(f".{self._log_path.name}.tmp-{os.getpid()}")
            temp_path.write_text("".join(lines), encoding="utf-8")
            os.replace(temp_path, self._log_path)
            self._write_hashtail(prev_hash)
        self.append({**record, "state": "log_redacted", "previous_tail": old_tail, "entries_changed": changed})
        return changed

    def find_unchecked_applies(self) -> list[dict]:
        """Edits written to disk whose check never finished: a killed process or
        a power cut, which no handler gets to clean up after."""
        unchecked: dict[str, dict] = {}
        for entry in self.read_all():
            change_id = entry.get("change_id")
            if entry.get("state") == "applied" and entry.get("apply_phase") == "confirmed":
                unchecked[change_id] = entry
            elif entry.get("state") in ("post_apply_check", "rolled_back", "rollback_failed", "failed"):
                unchecked.pop(change_id, None)
        return list(unchecked.values())

    def _lock(self) -> FileLock:
        return FileLock(self._log_path.with_name(self._log_path.name + ".lock"), timeout_seconds=30, poll_seconds=0.01)

    def _last_hash(self) -> str:
        """The last line's hash, which survives a crash before the hashtail was
        written. If entries are missing, chain from the hashtail instead so the
        break stays visible rather than being healed by the next append."""
        last = None
        if self._log_path.is_file():
            with self._log_path.open(encoding="utf-8") as handle:
                for line in handle:
                    if line.strip():
                        last = line
        entry = json.loads(last) if last else None
        tail = self._read_anchor()
        if self._tail_disagrees(tail, entry):
            return tail or _GENESIS_HASH
        return entry["hash"] if entry else _GENESIS_HASH

    def _read_anchor(self) -> str | None:
        if self._anchor_path.is_file():
            return self._anchor_path.read_text(encoding="utf-8").strip() or None
        return None

    @staticmethod
    def _tail_disagrees(tail: str | None, last: dict | None) -> bool:
        if tail is None:
            return False  # nothing remembered here: a first run or a new machine
        if last is None:
            return True
        return tail not in (last.get("hash"), last.get("prev_hash"))

    def _append_line(self, entry: dict) -> None:
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        with self._log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _write_hashtail(self, hash_hex: str) -> None:
        self._hashtail_path.parent.mkdir(parents=True, exist_ok=True)
        self._hashtail_path.write_text(hash_hex, encoding="utf-8")
        if self._anchor_path != self._hashtail_path:
            self._anchor_path.parent.mkdir(parents=True, exist_ok=True)
            self._anchor_path.write_text(hash_hex, encoding="utf-8")

    @staticmethod
    def _compute_hash(prev_hash: str, entry_minus_hash: dict) -> str:
        canonical = json.dumps(entry_minus_hash, sort_keys=True)
        return hashlib.sha256((prev_hash + canonical).encode("utf-8")).hexdigest()
