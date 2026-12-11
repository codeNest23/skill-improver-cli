"""Format adapters: skill_md, prompt_file, embedded, zip, pasted, github (plan.md §4)."""

from __future__ import annotations

import os
import re
import stat
from abc import ABC, abstractmethod
from pathlib import Path

from skillimprover.models import BodySection, ProposedDiff, SkillModel

_HEADING_PATTERN = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_SLUG_INVALID_CHARS = re.compile(r"[^a-z0-9]+")
_FENCE_PATTERN = re.compile(r"^\s{0,3}(`{3,}|~{3,})")


class FormatAdapter(ABC):
    """Reads one skill-source format into a SkillModel. Per plan.md §4:
    "only the adapter that produced a model may write it back — the
    normalizer never writes directly." `write()`/`write_full()` default
    to NotImplementedError so a format adapter not yet implemented
    doesn't have to stub them redundantly.
    """

    @abstractmethod
    def can_handle(self, path: Path) -> bool:
        """True if this adapter owns the format found at `path`."""

    @abstractmethod
    def read(self, path: Path) -> SkillModel:
        """Parse `path` into a SkillModel. Never raises on a malformed
        skill — see plan.md §5 stage 1's UNVERIFIED failure mode."""

    def write(self, skill: SkillModel, diff: ProposedDiff) -> None:
        """In-place, diff-based patch at `skill.source.path` — Apply's
        (P4) write-back mechanism."""
        raise NotImplementedError(f"{type(self).__name__}.write() is not implemented yet (plan.md §12)")

    def write_full(self, skill: SkillModel, target_path: Path) -> None:
        """Writes `skill`'s *complete current content* (not a diff) to
        `target_path`, which may not exist yet — Deliver's (P5)
        mechanism for pushing an already-applied skill to a target
        beyond its own source location (plan.md §9's "Claude Code
        global/project" rows: "write to ... through the same adapter
        that produced the model"). Unlike `write()`, there is nothing on
        disk at `target_path` to merge with — the model alone is the
        whole truth here."""
        raise NotImplementedError(f"{type(self).__name__}.write_full() is not implemented yet (plan.md §12)")


def slugify_heading(heading: str, *, used: set[str]) -> str:
    """Deterministic, collision-safe section id from a heading's text —
    shared by every markdown-bodied format (SKILL.md, system-prompt
    files) so the slugging rule is identical regardless of format."""
    base = _SLUG_INVALID_CHARS.sub("-", heading.lower()).strip("-") or "section"
    slug = base
    counter = 2
    while slug in used:
        slug = f"{base}-{counter}"
        counter += 1
    used.add(slug)
    return slug


def _headings(lines: list[str]) -> dict[int, str]:
    """{line index: title}, skipping fenced code, where `# ...` is a comment."""
    found: dict[int, str] = {}
    fence = None
    for i, line in enumerate(lines):
        marker = _FENCE_PATTERN.match(line)
        if fence is None:
            if marker:
                fence = marker.group(1)
            elif heading := _HEADING_PATTERN.match(line):
                found[i] = heading.group(2)
        elif marker and marker.group(1).startswith(fence) and not line.strip().lstrip(fence[0]):
            fence = None
    return found


def is_safe_name(name: str) -> bool:
    """A skill's name comes from the file being audited and ends up in paths."""
    return bool(name) and not name.startswith((".", "~")) and not any(c in name for c in "/\\\0\r\n")


def atomic_write(path: Path, content: str) -> None:
    """Temp file plus rename, keeping what a plain rename would lose: a symlink
    stays a link, and the file keeps its permissions and CRLF line endings."""
    target = Path(path).resolve()
    mode = None
    if target.is_file():
        mode = stat.S_IMODE(target.stat().st_mode)
        existing = target.read_bytes()
        if existing.count(b"\r\n") * 2 > existing.count(b"\n"):  # a CRLF file, not one stray line
            content = content.replace("\r\n", "\n").replace("\n", "\r\n")
    temp_path = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    temp_path.write_bytes(content.encode("utf-8"))
    if mode is not None:
        os.chmod(temp_path, mode)
    os.replace(temp_path, target)


def parse_markdown_sections(body_text: str) -> list[BodySection]:
    """Splits `body_text` into BodySection entries at each markdown
    heading, 1-indexed inclusive line_range (plan.md §4's
    `body_sections[].id`/`.line_range`). Shared by every format whose
    body is markdown with headings — currently SKILL.md and
    system-prompt files."""
    lines = body_text.split("\n")  # splitlines() would also break, and so rewrite, at form feeds and the like
    if lines[-1] == "":
        lines.pop()
    sections: list[BodySection] = []
    used_ids: set[str] = set()
    heading_starts: list[tuple[int, str | None]] = []

    headings = _headings(lines)
    first_heading_line = min(headings, default=None)
    if first_heading_line is None:
        if body_text.strip():
            heading_starts.append((1, None))
    else:
        if any(line.strip() for line in lines[:first_heading_line]):
            heading_starts.append((1, None))
        heading_starts.extend((i + 1, title) for i, title in headings.items())

    for idx, (start, heading) in enumerate(heading_starts):
        end = heading_starts[idx + 1][0] - 1 if idx + 1 < len(heading_starts) else len(lines)
        section_id = slugify_heading(heading if heading else "preamble", used=used_ids)
        text = "\n".join(lines[start - 1 : end])
        sections.append(BodySection(id=section_id, heading=heading, text=text, line_range=(start, end)))
    return sections


def render_sections(skill: SkillModel, new_text_by_section: dict[str, str] | None = None) -> str:
    """Reconstructs a full body from `skill.body_sections`, in line-range
    order, substituting `new_text_by_section` for touched ones — the
    same reconstruction `ProposeStage`/`ApplyStage` already rely on,
    exposed here so every markdown-bodied adapter's `write`/`write_full`
    can share it instead of each re-implementing section-joining."""
    overrides = new_text_by_section or {}
    ordered = sorted(skill.body_sections, key=lambda s: s.line_range[0])
    return "\n".join(overrides.get(s.id, s.text) for s in ordered)
