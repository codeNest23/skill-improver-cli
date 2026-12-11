"""Stage 1: Ingest/Normalize — raw source file(s) -> SkillModel + content_hash
(the full normalized model: frontmatter + body + touched_sections-relevant
metadata). Malformed frontmatter flags UNVERIFIED rather than failing;
marker overlap is a hard error (plan.md §5 stage 1, §4). Not yet
implemented — see plan.md §12 (P1)."""

from __future__ import annotations

from pathlib import Path

from skillimprover.adapters import FormatAdapter
from skillimprover.adapters.embedded import EmbeddedAdapter
from skillimprover.adapters.skill_md import SkillMdAdapter
from skillimprover.models import SkillModel


class NoAdapterError(Exception):
    """Raised when no registered FormatAdapter claims a given path."""


class IngestStage:
    """Picks the adapter that owns a path's format and asks it to read.
    Depends on a list of adapters passed in (dependency inversion) so
    adding a new format later (P5) means adding an adapter instance here,
    never editing this class (open/closed)."""

    def __init__(self, adapters: list[FormatAdapter]):
        self._adapters = adapters

    def reread(self, skill: SkillModel) -> SkillModel:
        """Read back a file just written. The tree is expectedly dirty then, so
        a repository source skips the preconditions its adapter applies."""
        if skill.source.kind != "git_repo":
            return self.ingest(skill.source.file)
        reader = EmbeddedAdapter() if skill.format == "prompt_embedded" else SkillMdAdapter()
        fresh = reader.read(skill.source.path)
        fresh.source = skill.source
        return fresh

    def ingest(self, path: Path) -> SkillModel:
        adapter = self._find_adapter(path)
        return adapter.read(path)

    def _find_adapter(self, path: Path) -> FormatAdapter:
        for adapter in self._adapters:
            if adapter.can_handle(path):
                return adapter
        raise NoAdapterError(f"no registered format adapter can read {path}")
