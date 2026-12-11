"""Single-file system-prompt adapter: whole file is the body, no frontmatter,
rewrite-whole-file write-back (plan.md §4's format-adapter table, row 2)."""

from __future__ import annotations

import hashlib
from pathlib import Path

from skillimprover.adapters import FormatAdapter, atomic_write, parse_markdown_sections, render_sections
from skillimprover.models import IngestStatus, ProposedDiff, SkillModel, SourceInfo


class PromptFileAdapter(FormatAdapter):
    """Any plain file that isn't a `SKILL.md` — deliberately broad,
    since discovery never auto-scans for this format (plan.md §4 only
    gives SKILL.md an unambiguous, file-based discovery signature); a
    user only ever reaches this adapter by explicitly naming the file
    on the command line, so treating "any file they pointed at" as a
    prompt-file skill matches their actual intent."""

    def can_handle(self, path: Path) -> bool:
        path = Path(path)
        return path.is_file() and path.name != "SKILL.md"

    def read(self, path: Path) -> SkillModel:
        path = Path(path)
        body_text = path.read_text(encoding="utf-8")
        warnings = [
            "system-prompt-file format has no frontmatter — name was derived from the filename, "
            "description could not be determined automatically"
        ]
        return SkillModel(
            skill_id=hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest(),
            name=path.stem,
            format="system_prompt_file",
            source=SourceInfo(kind="local_path", path=path),
            description="",
            body_sections=parse_markdown_sections(body_text),
            content_hash=hashlib.sha256(body_text.encode("utf-8")).hexdigest(),
            ingest_status=IngestStatus.UNVERIFIED,
            ingest_warnings=warnings,
        )

    def write(self, skill: SkillModel, diff: ProposedDiff) -> None:
        newline = "\n" if skill.source.path.read_text(encoding="utf-8").endswith("\n") else ""
        atomic_write(skill.source.path, render_sections(skill, diff.new_text_by_section).rstrip("\n") + newline)

    def write_full(self, skill: SkillModel, target_path: Path) -> None:
        target_path = Path(target_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target_path, render_sections(skill))
