"""Stage 1 with what a project knows about its skills: excluded paths
(plan.md §10), confirmed tests (§5 stage 6), and the warning when a file has
changed around its markers (§4)."""

from __future__ import annotations

import dataclasses
import json
import zipfile
from pathlib import Path

from skillimprover import git_utils
from skillimprover.adapters import FormatAdapter
from skillimprover.adapters.embedded import EmbeddedAdapter, MalformedMarkersError
from skillimprover.adapters.zip import NoSkillMdInArchiveError
from skillimprover.models import SkillModel, TestCase
from skillimprover.pipeline.guards import path_matches
from skillimprover.pipeline.ingest import IngestStage, NoAdapterError


class ConfirmedTests:
    """`.skillimprover/tests/<skill_id>.json`: only tests a person accepted."""

    def __init__(self, directory: Path):
        self._directory = directory

    def load(self, skill_id: str) -> list[TestCase]:
        path = self._directory / f"{skill_id}.json"
        if not path.is_file():
            return []
        return [TestCase(**{**raw, "confirmed_by_user": True}) for raw in json.loads(path.read_text(encoding="utf-8"))]

    def save(self, skill_id: str, tests: list[TestCase]) -> None:
        self._directory.mkdir(parents=True, exist_ok=True)
        rows = [{"id": t.id, "input": t.input, "covers_section": t.covers_section} for t in tests]
        (self._directory / f"{skill_id}.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")


class MarkerHashes:
    """What surrounded each marker block when its markers were approved."""

    def __init__(self, path: Path):
        self._path = path

    def get(self, skill_id: str) -> str | None:
        return self._read().get(skill_id)

    def set(self, skill_id: str, outside_hash: str) -> None:
        data = {**self._read(), skill_id: outside_hash}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def _read(self) -> dict:
        return json.loads(self._path.read_text(encoding="utf-8")) if self._path.is_file() else {}


class ProjectIngest(IngestStage):
    def __init__(self, adapters: list[FormatAdapter], project_root: Path, *, exclude_paths: list[str]):
        super().__init__(adapters)
        self._root = project_root
        self._exclude = exclude_paths
        self._tests = ConfirmedTests(project_root / ".skillimprover" / "tests")
        self._markers = MarkerHashes(project_root / ".skillimprover" / "markers.json")

    def ingest(self, path: Path) -> SkillModel:
        if path_matches(path, self._exclude, self._root):
            raise NoAdapterError("path is excluded by security.exclude_paths")
        file = Path(path) / "SKILL.md" if Path(path).is_dir() else Path(path)
        if git_utils.leaves_its_repository(file):
            raise NoAdapterError("it is a link that points outside its repository")
        try:
            skill = super().ingest(path)
        except (MalformedMarkersError, NoSkillMdInArchiveError, zipfile.BadZipFile, UnicodeDecodeError) as exc:
            raise NoAdapterError(str(exc)) from exc

        folder = skill.source.path.parent
        skill.assets = [a for a in skill.assets if not path_matches(folder / a.path, self._exclude, self._root)]
        skill.tests = self._tests.load(skill.skill_id) or skill.tests
        if skill.format == "prompt_embedded":
            recorded = self._markers.get(skill.skill_id)
            if recorded and recorded != EmbeddedAdapter.outside_hash(skill.source.path):
                skill.ingest_warnings = [
                    *skill.ingest_warnings,
                    "surrounding file changed since markers were added, re-check placement is still correct",
                ]
        return skill
