"""Stage 3F: Feedback intake — manual `skillimp feedback add` reports plus
optional opt-in local-only signal extraction; materializes a Finding only
once feedback.min_occurrences land within feedback.window_days (plan.md
§5 stage 3F, §7's Feedback intake and privacy section, §10).

Reports, findings and their completion are all entries in the signed audit
log, so a forged report fails MAC verification like a forged approval.

"Corroborating" means same skill and same `--section` (no section is its
own group): free-text notes cannot be matched by meaning without a model
call, and plan.md §5 allows none for manual entries.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from typing import Callable, ContextManager

from skillimprover.models import Finding, FindingCategory, SkillModel
from skillimprover.pipeline.log import AuditLog
from skillimprover.pipeline.skills_api import SECRET_PATTERN

_REPORT = "feedback_recorded"
_FINDING = "feedback_finding"
_PROCESSED = "feedback_processed"

# Checked in this order; the first match names the signal's category.
_CUES = (
    ("contradicted", re.compile(r"\b(wrong|incorrect|not right|contradict\w*)\b", re.I)),
    ("ignored", re.compile(r"\b(ignored|skipped|did ?n[o']t follow|did not follow)\b", re.I)),
    ("incomplete", re.compile(r"\b(missed|missing|forgot)\b", re.I)),
)


# Removing needs wider patterns than the upload check's detecting: the whole value, not just its start.
# The ending must be letters, so a package pin such as react@18.2.0 is not taken for an address.
_REMOVE = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL),
    re.compile(r"\bBearer\s+[\w.~+/=-]{8,}"),
    re.compile(r"\bgithub_pat_\w+"),
    # The name may sit inside a longer one (AWS_SECRET_ACCESS_KEY). Eight characters or
    # quotes are needed, so "token: field is missing" stays readable.
    re.compile(r"(?i)(?<![A-Za-z0-9])\w*(api[_-]?key|secret|password|passwd|token)\w*\s*[:=]\s*(\"[^\"]*\"|'[^']*'|\S{8,})"),
    re.compile(r"[\w.+-]+@(?!\d+\.\d)[\w-]+(\.[\w-]+)*\.[A-Za-z]{2,}\b"),
)


def redact(text: str) -> str:
    """Removes what looks like a credential or an email address. A pattern
    match, not a guarantee: it cannot know names or internal facts."""
    for pattern in _REMOVE:
        text = pattern.sub("[redacted]", text)
    return SECRET_PATTERN.sub(b"[redacted]", text.encode("utf-8")).decode("utf-8", "replace")


class FeedbackLogUntrusted(Exception):
    pass


class LocalSignalExtractor:
    """A local keyword heuristic — no model call, nothing leaves the
    machine. Returns only (section id, category) pairs, never text. Meant
    to miss rather than guess: the transcript must name the skill, and one
    user turn (or plain-text line) must both name a section and carry a
    correction cue."""

    def extract(self, skill: SkillModel, transcript: str) -> list[tuple[str, str]]:
        if skill.name.lower() not in transcript.lower():
            return []
        signals: dict[tuple[str, str], None] = {}
        sections = [(s.id, self._reference_pattern(s.id, s.heading)) for s in skill.body_sections if s.heading]
        for chunk in self._user_chunks(transcript):
            category = next((name for name, cue in _CUES if cue.search(chunk)), None)
            if category is None:
                continue
            for section_id, pattern in sections:
                if pattern.search(chunk):
                    signals[(section_id, category)] = None
        return list(signals)

    @staticmethod
    def _reference_pattern(section_id: str, heading: str) -> re.Pattern:
        title = heading.lstrip("#").strip()
        names = "|".join({re.escape(section_id), re.escape(title)})
        quote = "['\"`]?"
        forms = [rf"\bsection\s+{quote}(?:{names})\b", rf"\b(?:{names}){quote}\s+section\b", rf"##\s*(?:{names})\b"]
        if " " in title:
            forms.append(rf"\b{re.escape(title)}\b")  # a multi-word heading is specific enough on its own
        return re.compile("|".join(forms), re.I)

    @staticmethod
    def _user_chunks(transcript: str) -> list[str]:
        """JSONL session records contribute only user-authored text (not
        assistant turns or tool results); any other line counts as is."""
        chunks: list[str] = []
        for line in transcript.splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                chunks.append(line)
                continue
            if not isinstance(record, dict):
                continue
            message = record.get("message") if isinstance(record.get("message"), dict) else record
            if "user" not in (record.get("type"), message.get("role")):
                continue
            content = message.get("content")
            if isinstance(content, str):
                chunks.append(content)
            elif isinstance(content, list):
                chunks.extend(
                    str(part.get("text", "")) for part in content if isinstance(part, dict) and part.get("type") == "text"
                )
        return chunks


class FeedbackStage:
    def __init__(
        self,
        log: AuditLog,
        *,
        min_occurrences: int,
        window_days: int,
        tool_version: str,
        lock: Callable[[str], ContextManager] = lambda _key: nullcontext(),
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        extractor: LocalSignalExtractor | None = None,
        redact_notes: bool = True,
    ):
        self._log = log
        self._min_occurrences = min_occurrences
        self._window = timedelta(days=window_days)
        self._tool_version = tool_version
        self._lock = lock
        self._clock = clock
        self._extractor = extractor or LocalSignalExtractor()
        self._redact = redact_notes

    def record(
        self,
        skill_name: str,
        skill_id: str,
        note: str | None,
        *,
        actor_id: str,
        section: str | None = None,
        source: str = "manual",
        category: str | None = None,
        session_key: str | None = None,
    ) -> dict:
        if note and self._redact:  # before it is logged: the log is append-only, so it cannot be cleaned later
            note = redact(note)
        return self._append(
            _REPORT,
            report_id=f"fb_{uuid.uuid4().hex[:12]}",
            skill=skill_name,
            skill_id=skill_id,
            note=note,
            section=section,
            source=source,
            category=category,
            session_key=session_key,
            actor={"type": "human", "id": actor_id, "role": "reporter"},
        )

    def record_local_signals(self, skill: SkillModel, transcript: str, *, actor_id: str, session_id: str = "") -> list[dict]:
        """One report per (section, category) per session, ever — one
        session must not corroborate itself, however often it is rescanned
        or how much it has grown. Only a hash of `session_id` is kept."""
        session_key = hashlib.sha256((session_id or transcript).encode("utf-8")).hexdigest()
        with self._lock(f"feedback-{skill.skill_id}"):
            seen = {
                (e.get("section"), e.get("category"))
                for e in self.reports(skill.skill_id)[0]
                if e.get("session_key") == session_key
            }
            return [
                self.record(
                    skill.name, skill.skill_id, None, actor_id=actor_id, section=section,
                    source="local_signal", category=category, session_key=session_key,
                )
                for section, category in self._extractor.extract(skill, transcript)
                if (section, category) not in seen
            ]

    def reports(self, skill_id: str | None = None) -> tuple[list[dict], list[dict]]:
        """(trusted, quarantined). A report whose actor is not a named
        human is quarantined and never counts toward the threshold."""
        trusted, quarantined = [], []
        for entry in self._entries():
            if entry.get("state") != _REPORT or (skill_id and entry.get("skill_id") != skill_id):
                continue
            actor = entry.get("actor")
            human = isinstance(actor, dict) and actor.get("type") == "human" and bool(actor.get("id"))
            (trusted if human else quarantined).append(entry)
        return trusted, quarantined

    def materialize(self, skill_id: str) -> list[dict]:
        """Turns each group of enough recent, not-yet-used reports into one
        finding entry and returns the new ones."""
        with self._lock(f"feedback-{skill_id}"):
            used = {
                report_id
                for e in self._entries()
                if e.get("state") == _FINDING
                for report_id in e.get("report_ids", [])
            }
            cutoff = self._clock() - self._window
            groups: dict[str | None, list[dict]] = {}
            for report in self.reports(skill_id)[0]:
                if report["report_id"] not in used and datetime.fromisoformat(report["ts"]) >= cutoff:
                    groups.setdefault(report.get("section"), []).append(report)
            return [
                self._append_finding(section, reports)
                for section, reports in groups.items()
                if len(reports) >= self._min_occurrences
            ]

    def pending(self) -> list[dict]:
        entries = self._entries()
        done = {e.get("finding_id") for e in entries if e.get("state") == _PROCESSED}
        return [e for e in entries if e.get("state") == _FINDING and e.get("finding_id") not in done]

    def mark_processed(self, finding_id: str) -> None:
        self._append(_PROCESSED, finding_id=finding_id)

    @staticmethod
    def to_finding(entry: dict) -> Finding:
        return Finding(
            category=FindingCategory.FEEDBACK,
            detail=entry["detail"],
            severity="medium",
            sections=[entry["section"]] if entry.get("section") else [],
            occurrences=entry["occurrences"],
        )

    def _append_finding(self, section: str | None, reports: list[dict]) -> dict:
        described = [
            report["note"]
            if report.get("note")
            else f"a local session signal: the instruction in section '{section}' was {report.get('category')}"
            for report in reports
        ]
        return self._append(
            _FINDING,
            finding_id=f"fbf_{uuid.uuid4().hex[:12]}",
            skill=reports[0]["skill"],
            skill_id=reports[0]["skill_id"],
            section=section,
            occurrences=len(reports),
            report_ids=[r["report_id"] for r in reports],
            detail=f"User feedback ({len(reports)} reports): " + " | ".join(described),
        )

    def _entries(self) -> list[dict]:
        result = self._log.verify()
        if not result.ok:
            raise FeedbackLogUntrusted(f"audit log is untrusted at entry {result.broken_at}: {result.reason}")
        return self._log.read_all()

    def _append(self, state: str, **fields) -> dict:
        return self._log.append(
            {"state": state, "ts": self._clock().isoformat(), "tool_version": self._tool_version, **fields}
        )
