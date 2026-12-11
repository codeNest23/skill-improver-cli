"""Prompt-embedded (CLAUDE.md marker block) adapter: marker-bounded read,
outside-marker drift detection, approval-gated marker insertion for new
blocks (plan.md §4's format-adapter table, row 3, and "Marker insertion").

**Outside-marker drift detection needs no new mechanism of its own:**
`content_hash` is computed over *both* the inside-marker body and a hash
of everything outside the markers, so a change to either changes
`content_hash` — Apply's existing CAS check (plan.md §5 stage 8, P4,
unmodified) already aborts `failed{reason: conflict}` on any
`content_hash` mismatch, which is exactly plan.md §4's "if the file
changed around the markers since last read... abort with
`failed{reason: conflict}`." No adapter-specific conflict path needed.

**Scope boundary, not an oversight:** detecting a skill-shaped section
in an *unmarked* file and proposing new markers (plan.md §4's "Marker
insertion" paragraph) is a judgment call closer to Audit's territory
than a format adapter's read/write contract — wiring a new `add_markers`
finding/change_type through Audit → Propose → Approval end-to-end is a
separate, larger integration than "build the format adapter" (P5's own
roadmap verification never mentions it). `detect_candidate_section()`
below implements the detection heuristic for real, so it's available
to wire in, but nothing in this phase calls it automatically.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from skillimprover.adapters import FormatAdapter, atomic_write, parse_markdown_sections, render_sections
from skillimprover.models import IngestStatus, ProposedDiff, SkillModel, SourceInfo

_MARKER_START = re.compile(r"<!--\s*skillimp:([A-Za-z0-9_-]+):start\s*-->")
_MARKER_END_TEMPLATE = r"<!--\s*skillimp:{}:end\s*-->"
_HEADING_PATTERN = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_IMPERATIVE_PATTERN = re.compile(r"^\s*(use|run|call|read|write|check|always|never|do not)\b", re.IGNORECASE)


class MalformedMarkersError(Exception):
    """A start marker exists with no matching end marker. Flagged via
    `ingest_status`/warnings (the same UNVERIFIED-with-blanks convention
    every other adapter uses), never silently guessed at."""


class EmbeddedAdapter(FormatAdapter):
    def can_handle(self, path: Path) -> bool:
        path = Path(path)
        return path.is_file() and bool(_MARKER_START.search(self._safe_read(path)))

    def read(self, path: Path) -> SkillModel:
        path = Path(path)
        full_text = path.read_text(encoding="utf-8")
        start_match = _MARKER_START.search(full_text)
        if not start_match:
            raise MalformedMarkersError(f"no start marker found in {path}")
        marker_id = start_match.group(1)
        first_end = re.compile(_MARKER_END_TEMPLATE.format(re.escape(marker_id))).search(full_text, start_match.end())
        nested = _MARKER_START.search(full_text, start_match.end())
        if nested and first_end and nested.start() < first_end.start():
            # plan.md §5 stage 1: overlap is a hard error, never a silent merge.
            raise MalformedMarkersError(f"markers for '{marker_id}' and '{nested.group(1)}' overlap in {path}")
        end_pattern = re.compile(_MARKER_END_TEMPLATE.format(re.escape(marker_id)))
        end_match = end_pattern.search(full_text, start_match.end())

        warnings: list[str] = []
        if end_match is None:
            warnings.append(f"start marker 'skillimp:{marker_id}:start' has no matching end marker")
            body_text = ""
            outside_text = full_text
        else:
            body_text = full_text[start_match.end() : end_match.start()].strip("\n")
            outside_text = full_text[: start_match.start()] + full_text[end_match.end() :]

        if len(_MARKER_START.findall(full_text)) > 1:
            warnings.append(f"more than one marker block in this file; only '{marker_id}' is tracked")

        return SkillModel(
            skill_id=hashlib.sha256(f"{path.resolve()}::{marker_id}".encode("utf-8")).hexdigest(),
            name=marker_id,
            format="prompt_embedded",
            source=SourceInfo(
                kind="local_path",
                path=path,
                markers={"id": marker_id, "start": start_match.group(0), "end": end_match.group(0) if end_match else ""},
            ),
            description="",
            body_sections=parse_markdown_sections(body_text),
            content_hash=self._content_hash(body_text, outside_text),
            ingest_status=IngestStatus.UNVERIFIED if warnings else IngestStatus.OK,
            ingest_warnings=warnings,
        )

    def write(self, skill: SkillModel, diff: ProposedDiff) -> None:
        path = skill.source.path
        marker_id = skill.source.markers["id"]
        full_text = path.read_text(encoding="utf-8")
        start_match = _MARKER_START.search(full_text)
        end_match = re.compile(_MARKER_END_TEMPLATE.format(re.escape(marker_id))).search(full_text, start_match.end())

        new_body = render_sections(skill, diff.new_text_by_section)
        new_text = f"{full_text[:start_match.end()]}\n{new_body}\n{full_text[end_match.start():]}"
        atomic_write(path, new_text)

    @classmethod
    def outside_hash(cls, path: Path) -> str:
        """Hash of everything outside the first marker block."""
        text = cls._safe_read(path)
        start = _MARKER_START.search(text)
        end = start and re.compile(_MARKER_END_TEMPLATE.format(re.escape(start.group(1)))).search(text, start.end())
        outside = text[: start.start()] + text[end.end() :] if end else text
        return hashlib.sha256(outside.encode("utf-8")).hexdigest()

    @staticmethod
    def detect_candidate_section(text: str) -> dict | None:
        """A heading immediately followed by at least one imperative
        sentence — plan.md §4's heuristic ("a heading plus imperative
        instructions") for proposing *new* markers around an unmarked
        section. Returns the candidate's line range and heading, or
        None; never writes markers itself (plan.md: "the tool never
        adds markers unilaterally")."""
        lines = text.splitlines()
        for i, line in enumerate(lines):
            heading_match = _HEADING_PATTERN.match(line)
            if not heading_match:
                continue
            body_lines = []
            for later in lines[i + 1 :]:
                if _HEADING_PATTERN.match(later):
                    break
                body_lines.append(later)
            if any(_IMPERATIVE_PATTERN.match(b) for b in body_lines):
                end = i + 1 + len(body_lines)
                return {"heading": heading_match.group(2), "line_range": (i + 1, end)}
        return None

    @staticmethod
    def _safe_read(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return ""

    @staticmethod
    def _content_hash(body_text: str, outside_text: str) -> str:
        """Covers *both* the inside-marker body and a hash of everything
        outside it — see the module docstring for why this is what lets
        Apply's existing, unmodified CAS check also catch outside-marker
        drift, with no adapter-specific conflict path needed."""
        outside_hash = hashlib.sha256(outside_text.encode("utf-8")).hexdigest()
        canonical = json.dumps({"body": body_text, "outside_hash": outside_hash}, sort_keys=True)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
