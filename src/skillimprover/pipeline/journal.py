"""Stage 10: what goes into the audit log beyond Apply's own entries, and
the two views derived from it — the markdown changelog and the memory
index (plan.md §5 stage 10, §6).

Both views are projections of the log: the changelog is regenerated from it
on every write, and `decisions` is what `memory rebuild` replays.
"""

from __future__ import annotations

import os
import re
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from skillimprover.models import ProposedDiff, ResearchResult, SkillModel, TestResult
from skillimprover.pipeline.log import AuditLog


class ChangeJournal:
    """Appends the transitions that happen before Apply. Raises OSError if
    the log cannot be written; the caller must not carry on past that."""

    def __init__(self, log: AuditLog, *, tool_version: str):
        self._log = log
        self._tool_version = tool_version

    def proposed(self, change_id: str, skill: SkillModel, diff: ProposedDiff, research: ResearchResult | None) -> None:
        recommendation = research.version_recommendation if research else None
        self._append(
            change_id,
            skill,
            "proposed",
            finding_category=diff.finding.category.value,
            hunk_shape=diff.shape(),
            touched_sections=diff.touched_sections,
            change_type=diff.change_type.value,
            risk_level=diff.risk_level.value,
            diff=diff.hunk,
            reason=diff.reason,
            evidence=[asdict(e) for e in research.evidence] if research else [],
            version_recommendation=asdict(recommendation) if recommendation else None,
        )

    def tested(self, change_id: str, skill: SkillModel, result: TestResult) -> None:
        self._append(
            change_id,
            skill,
            "tested",
            test_scores={
                "old": result.old_score,
                "new": result.new_score,
                "held_out_pass": result.held_out_pass,
                "wins": result.wins, "losses": result.losses, "ties": result.ties, "verdict": result.verdict,
                "tests_run": result.tests_run,
                "coverage_of_touched_sections": result.coverage_of_touched_sections,
            },
        )

    def awaiting_approval(self, change_id: str, skill: SkillModel) -> None:
        self._append(change_id, skill, "awaiting_approval")

    def decided(self, change_id: str, skill: SkillModel, *, approved: bool, actor: str, at: str, risk_level: str, detail: str | None) -> None:
        self._append(
            change_id, skill, "approved" if approved else "rejected", actor=actor, at=at, risk_level=risk_level, detail=detail
        )

    def event(self, skill: SkillModel, state: str, *, change_id: str | None = None, **fields) -> None:
        """Anything else worth keeping: suppressions, cache reuse, requested changes."""
        self._append(change_id, skill, state, **fields)

    def entries(self) -> list[dict]:
        return self._log.read_all()

    def _append(self, change_id: str, skill: SkillModel, state: str, **fields) -> None:
        self._log.append(
            {
                "change_id": change_id,
                "ts": datetime.now(timezone.utc).isoformat(),
                "skill": skill.name,
                "skill_id": skill.skill_id,
                "state": state,
                "version_before": skill.content_hash,
                "tool_version": self._tool_version,
                **fields,
            }
        )


def decisions(entries: list[dict]) -> Iterator[tuple[str, str, str, str, str]]:
    """(kind, skill_id, hunk_shape, reason, at) in log order, where kind is
    "approved", "rejected", "retracted", "note", "note_removed" or "baseline". Entries are paired by change_id
    because pull_request decisions carry only that."""
    known: dict[str, dict] = {}
    for entry in entries:
        change = known.setdefault(entry.get("change_id"), {})
        change.update({k: entry[k] for k in ("skill_id", "hunk_shape", "reason") if k in entry and k not in change})
        state = entry.get("state")
        if state in ("user_note", "user_note_removed"):
            actor = entry.get("actor")
            # plan.md §5: a note whose actor is not a person is quarantined.
            if isinstance(actor, dict) and actor.get("type") == "human" and actor.get("id"):
                kind = "note" if state == "user_note" else "note_removed"
                yield kind, entry["skill_id"], "", entry["note"], entry.get("ts", "")
            continue
        if state == "tested" and "skill_id" in entry and "test_scores" in entry and entry["test_scores"].get("tests_run", 1):
            yield "baseline", entry["skill_id"], "", str(entry["test_scores"]["new"]), entry.get("ts", "")
            continue
        if state not in ("approved", "rejected", "rolled_back") or not {"skill_id", "hunk_shape"} <= change.keys():
            continue
        if state == "rejected":
            reason = entry.get("detail") or entry.get("reason") or "rejected via CLI"
        else:
            reason = change.get("reason", "")
        kind = "retracted" if state == "rolled_back" else state
        yield kind, change["skill_id"], change["hunk_shape"], reason, entry.get("at") or entry.get("ts", "")


class ChangelogWriter:
    """One file per skill, one section per change that is live on disk."""

    def __init__(self, directory: Path):
        self._directory = directory

    def write(self, entries: list[dict]) -> None:
        sections: dict[str, list[str]] = {}
        for change_id, change in self._live_changes(entries).items():
            sections.setdefault(self._file_name(change["skill"]), []).append(self._section(change_id, change))
        if not sections:
            return
        self._directory.mkdir(parents=True, exist_ok=True)
        for name, parts in sections.items():
            path = self._directory / name
            temp_path = path.with_name(f".{name}.tmp-{os.getpid()}")
            header = "<!-- Generated by skillimp from log.jsonl; edits are overwritten. -->\n\n"
            temp_path.write_text(header + "\n".join(parts), encoding="utf-8")
            os.replace(temp_path, path)

    @staticmethod
    def _live_changes(entries: list[dict]) -> dict[str, dict]:
        """Changes that were applied and not since rolled back, merged into
        one record each."""
        changes: dict[str, dict] = {}
        for entry in entries:
            change_id, state = entry.get("change_id"), entry.get("state")
            if change_id is None:
                continue
            change = changes.setdefault(change_id, {})
            if state == "delivered":
                change["delivered_to"] = entry.get("targets")
            if state == "approved":
                change["approved_by"], change["approved_at"] = entry.get("actor"), entry.get("at") or entry.get("ts")
            elif state == "post_apply_check" and entry.get("result") == "passed":
                change["live"] = True
            elif state == "rollback_failed":
                change["live"], change["warning"] = True, "Post-apply check failed and the change was not reverted."
            elif state == "rolled_back":
                change["live"] = False
            # First value wins: `proposed` holds the change's own reason, later
            # entries reuse that key for failure messages.
            for key, value in entry.items():
                change.setdefault(key, value)
        return {cid: c for cid, c in changes.items() if c.get("live") and "diff" in c}

    @staticmethod
    def _file_name(skill_name: str) -> str:
        return (re.sub(r"[^A-Za-z0-9._-]+", "-", skill_name).strip(".-") or "skill") + ".md"

    @classmethod
    def _section(cls, change_id: str, change: dict) -> str:
        reason = cls._one_line(change.get("reason", ""))
        evidence = change.get("evidence") or []
        tiers = ", ".join(sorted({e["source_tier"] for e in evidence}))
        facts = [f"**Risk:** {change.get('risk_level', 'unknown')}",
                 f"**Evidence:** {len(evidence)} source(s)" + (f" ({tiers})" if tiers else "")]
        scores = change.get("test_scores")
        if scores:
            held_out = {True: "pass", False: "fail", None: "not run"}[scores.get("held_out_pass")]
            facts.append(
                f"**Tests:** {scores['old']:.2f} → {scores['new']:.2f} "
                f"(held-out: {held_out}, coverage: {scores['coverage_of_touched_sections']:.0%})"
            )
        lines = [f"## {change.get('ts', '')[:10]} — {reason} ({change_id})", "", " · ".join(facts), ""]
        if change.get("warning"):
            lines += [f"**Warning:** {change['warning']}", ""]
        recommendation = change.get("version_recommendation")
        if recommendation:
            lines += [f"Version choice: {recommendation['chosen']}. {cls._one_line(recommendation['rationale'])}", ""]
        lines += [
            f"- {cls._one_line(e['claim'])} — <{cls._one_line(e['url'])}> (published "
            f"{e.get('source_published_at') or 'unknown'}, retrieved {e.get('retrieved_at', '')[:10]})"
            for e in evidence
        ]
        delivered = f" · Delivered to: {', '.join(change['delivered_to'])}." if change.get("delivered_to") else ""
        lines += ["", f"Approved by {change.get('approved_by')} at {change.get('approved_at')}{delivered}.", ""]
        return "\n".join(lines)

    @staticmethod
    def _one_line(text: str) -> str:
        """Model- and web-sourced text must not add headings of its own."""
        return " ".join(str(text).split())
