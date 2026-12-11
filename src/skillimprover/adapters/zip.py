"""Zip-upload adapter: extract to scratch dir, require a `SKILL.md` at some
top level (mirrors F2's packaging rule) (plan.md §4's format-adapter
table, row 5).

A decorator, not a parser of its own: it extracts into
`.skillimprover/scratch/zip/<hash>/`, delegates the actual SKILL.md
parsing to an inner `FormatAdapter` (SkillMdAdapter by default — F2
requires a `SKILL.md` at the extracted root regardless of what else the
zip carries), then relabels the result's `source` as `kind: zip` with
`archive_path` pointing at the original `.zip`. `write()`/`write_full()`
re-extract fresh rather than trust any scratch state a prior `read()`
left behind, since those could be two separate process invocations.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import uuid
import zipfile
from pathlib import Path

from skillimprover.adapters import FormatAdapter
from skillimprover.adapters.skill_md import SkillMdAdapter
from skillimprover.models import ProposedDiff, SkillModel, SourceInfo


class NoSkillMdInArchiveError(Exception):
    """plan.md §4/F2: "require a SKILL.md at some top level" — raised
    when a zip has none, rather than silently treating it as a
    different, emptier skill."""


class ZipAdapter(FormatAdapter):
    def __init__(self, inner: FormatAdapter | None = None, scratch_dir: Path | None = None):
        self._inner = inner or SkillMdAdapter()
        self._scratch_dir = scratch_dir or Path(".skillimprover/scratch/zip")

    def can_handle(self, path: Path) -> bool:
        path = Path(path)
        return path.is_file() and path.suffix == ".zip"

    def read(self, path: Path) -> SkillModel:
        archive_path = Path(path).resolve()
        extracted_root = self._extract(archive_path)
        skill_md_dir = self._find_skill_md_dir(extracted_root)
        skill = self._inner.read(skill_md_dir)
        skill.source = SourceInfo(kind="zip", path=skill.source.path, archive_path=archive_path)
        return skill

    def write(self, skill: SkillModel, diff: ProposedDiff) -> None:
        archive_path = skill.source.archive_path
        extracted_root = self._extract(archive_path)
        skill_md_dir = self._find_skill_md_dir(extracted_root)
        fresh_inner_skill = self._inner.read(skill_md_dir)
        self._inner.write(fresh_inner_skill, diff)
        self._rezip(extracted_root, archive_path)

    def write_full(self, skill: SkillModel, target_path: Path, extra_files: dict[str, str] | None = None) -> None:
        """Builds a fresh zip at `target_path` from `skill`'s current
        state — the same packaging rule (F2) used for reading, and the
        mechanism `pipeline/deliver.py`'s Download/claude.ai adapters
        reuse rather than duplicating zip-building. `extra_files`
        (relative path -> text content) is for Download's "changelog
        entry included inside the zip" (plan.md §9) — written alongside
        the skill's own top-level directory, not inside it.

        The staging dir is keyed by a fresh uuid per call (not by pid,
        which stays constant across every call in one process — e.g.
        delivering to Download and then Claude API in the same `apply`
        run) and removed again once the zip is built, mirroring
        `_extract()`'s own clean-before-use discipline so stale files
        from an unrelated earlier call can never leak into this zip."""
        staging_root = self._scratch_dir / f"write_full-{uuid.uuid4().hex}"
        if staging_root.exists():
            shutil.rmtree(staging_root)
        try:
            skill_dir = staging_root / skill.name
            self._inner.write_full(skill, skill_dir)
            for relative_path, content in (extra_files or {}).items():
                extra_path = staging_root / relative_path
                extra_path.parent.mkdir(parents=True, exist_ok=True)
                extra_path.write_text(content, encoding="utf-8")
            self._rezip(staging_root, Path(target_path))
        finally:
            shutil.rmtree(staging_root, ignore_errors=True)

    def _extract(self, archive_path: Path) -> Path:
        digest = hashlib.sha256(str(archive_path).encode("utf-8")).hexdigest()[:16]
        extracted_root = self._scratch_dir / digest
        if extracted_root.exists():
            shutil.rmtree(extracted_root)
        extracted_root.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive_path) as archive:
            for info in archive.infolist():
                written = Path(archive.extract(info, extracted_root))
                mode = (info.external_attr >> 16) & 0o777
                if mode and written.is_file():
                    written.chmod(mode | 0o600)  # keep scripts executable
        return extracted_root

    @staticmethod
    def _find_skill_md_dir(extracted_root: Path) -> Path:
        matches = sorted(extracted_root.rglob("SKILL.md"))
        if not matches:
            raise NoSkillMdInArchiveError(f"no SKILL.md found anywhere under the extracted archive at {extracted_root}")
        return matches[0].parent

    @staticmethod
    def _rezip(source_root: Path, archive_path: Path) -> None:
        """Re-zips `source_root` preserving its top-level directory
        layout (plan.md §4: "same top-level layout"), atomically."""
        archive_path = Path(archive_path)
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = archive_path.with_name(f".{archive_path.name}.tmp-{os.getpid()}")
        with zipfile.ZipFile(temp_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for file_path in sorted(source_root.rglob("*")):
                if file_path.is_file():
                    archive.write(file_path, arcname=file_path.relative_to(source_root))
        if archive_path.exists():
            os.chmod(temp_path, archive_path.stat().st_mode & 0o777)
        os.replace(temp_path, archive_path)
