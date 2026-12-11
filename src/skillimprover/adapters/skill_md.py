"""SKILL.md folder adapter: frontmatter+body+scripts/references/assets read,
section-scoped write-back (plan.md §4's format-adapter table, row 1)."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path

import yaml

from skillimprover.adapters import FormatAdapter, atomic_write, is_safe_name, parse_markdown_sections, render_sections
from skillimprover.models import (
    AssetRef,
    Dependencies,
    DependencyLibrary,
    DependencyTechnique,
    IngestStatus,
    ProposedDiff,
    SkillModel,
    SourceInfo,
)

_FRONTMATTER_PATTERN = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)
_ASSET_DIR_NAMES = ("scripts", "references", "assets")


def _split_frontmatter(raw_text: str) -> tuple[dict, str, list[str]]:
    """Returns (frontmatter_dict, body_text, warnings). Never raises —
    plan.md §5 stage 1: malformed frontmatter flags UNVERIFIED with
    blanks, it does not abort ingestion."""
    warnings: list[str] = []
    match = _FRONTMATTER_PATTERN.match(raw_text)
    if not match:
        return {}, raw_text, ["no YAML frontmatter block found (expected a leading '---' ... '---')"]
    frontmatter_text, body_text = match.group(1), match.group(2)
    try:
        frontmatter = yaml.safe_load(frontmatter_text)
    except yaml.YAMLError as exc:
        return {}, body_text, [f"frontmatter is not valid YAML: {exc}"]
    if not isinstance(frontmatter, dict):
        return {}, body_text, ["frontmatter did not parse to a mapping"]
    return frontmatter, body_text, warnings


def _header_of(raw_text: str) -> str:
    """The frontmatter block exactly as written. An edit only ever changes the
    body, so comments, quoting and unknown keys are carried over untouched."""
    match = _FRONTMATTER_PATTERN.match(raw_text)
    return raw_text[: match.start(2)] if match else ""


_DESCRIPTION_LINES = re.compile(r"(?m)^description:.*(?:\n(?:[ \t]+.*|[ \t]*(?=\n[ \t])))*")


def replace_description(header: str, description: str) -> str:
    """Rewrites only the `description` entry, and proves that nothing else moved."""
    old_entry = _DESCRIPTION_LINES.search(header)
    # A comment needs a space (or the line start) before "#", and is not inside quotes: "C#" is neither.
    unquoted = re.sub(r"\"[^\"\n]*\"|'[^'\n]*'", "", old_entry.group()) if old_entry else ""
    if re.search(r"(?m)(?:^|\s)#|^description:\s*&", unquoted):
        # Parsing cannot show that a comment or an anchor went missing.
        raise OSError("the description entry holds a comment or an anchor; edit it by hand")
    quoted = json.dumps(description, ensure_ascii=False)  # a valid YAML double-quoted string
    new_header, count = _DESCRIPTION_LINES.subn(lambda _m: f"description: {quoted}", header, count=1)
    before, after = (yaml.safe_load(_FRONTMATTER_PATTERN.match(h).group(1)) for h in (header, new_header))
    if count != 1 or after != {**before, "description": description}:
        raise OSError("the description could not be replaced without changing other settings")
    return new_header


def _frontmatter_from_model(skill: SkillModel, base: dict) -> dict:
    """Builds the frontmatter to write, overlaying only the fields
    SkillModel actually models onto `base` — any other key `base`
    already carries (license, compatibility, metadata, ...) survives
    untouched. `base` is `{}` for a brand-new target (write_full) or the
    on-disk frontmatter re-read fresh (write)."""
    frontmatter = dict(base)
    frontmatter["name"] = skill.name
    frontmatter["description"] = skill.description
    if skill.tools_allowed:
        frontmatter["allowed-tools"] = " ".join(skill.tools_allowed)
    if skill.triggers:
        frontmatter["triggers"] = skill.triggers
    if skill.dependencies.libraries or skill.dependencies.techniques:
        frontmatter["dependencies"] = {
            "libraries": [
                {"name": lib.name, "version_constraint": lib.version_constraint} for lib in skill.dependencies.libraries
            ],
            "techniques": [{"name": tech.name} for tech in skill.dependencies.techniques],
        }
    return frontmatter


def _parse_dependencies(raw: object) -> Dependencies:
    """`dependencies:` is a skillimprover-specific, optional frontmatter
    extension — plan.md's own §2 fact table (F8) only verifies
    name/description/allowed-tools/license/compatibility/metadata as real
    SKILL.md frontmatter keys, so this never invents extraction from
    freeform prose; an absent key just means empty Dependencies()."""
    if not isinstance(raw, dict):
        return Dependencies()
    libraries = [
        DependencyLibrary(
            name=str(lib.get("name", "")),
            version_constraint=lib.get("version_constraint"),
            last_verified=lib.get("last_verified"),
        )
        for lib in raw.get("libraries", []) or []
        if isinstance(lib, dict) and lib.get("name")
    ]
    techniques = [
        DependencyTechnique(
            name=str(tech.get("name", "")),
            source_url=tech.get("source_url"),
            last_verified=tech.get("last_verified"),
        )
        for tech in raw.get("techniques", []) or []
        if isinstance(tech, dict) and tech.get("name")
    ]
    return Dependencies(libraries=libraries, techniques=techniques)


def _list_assets(skill_dir: Path) -> list[AssetRef]:
    assets: list[AssetRef] = []
    root = skill_dir.resolve()
    for dir_name in _ASSET_DIR_NAMES:
        asset_dir = skill_dir / dir_name
        if not asset_dir.is_dir():
            continue
        for file_path in sorted(asset_dir.rglob("*")):
            # A link pointing outside the folder would put that file into every package and upload.
            if file_path.is_file() and root in file_path.resolve().parents:
                assets.append(
                    AssetRef(
                        path=file_path.relative_to(skill_dir),
                        type=dir_name,
                        size_bytes=file_path.stat().st_size,
                    )
                )
    return assets


class SkillMdAdapter(FormatAdapter):
    """Reads a `<dir>/SKILL.md` skill into a SkillModel, and — as of P4 —
    writes a ProposedDiff back. `skill` is assumed fresh (Apply
    re-ingests immediately before writing, as part of its own CAS
    check, plan.md §5 stage 8); `write()` itself does no re-reading or
    conflict detection — that's Apply's job, not the adapter's."""

    def can_handle(self, path: Path) -> bool:
        resolved = self._resolve_skill_md_path(path)
        return resolved.name == "SKILL.md" and resolved.is_file()

    def read(self, path: Path) -> SkillModel:
        resolved = self._resolve_skill_md_path(path)
        skill_dir = resolved.parent
        raw_text = resolved.read_text(encoding="utf-8")
        frontmatter, body_text, warnings = _split_frontmatter(raw_text)

        name = str(frontmatter.get("name") or "")
        if name and not is_safe_name(name):
            warnings.append(f"frontmatter 'name' {name!r} is not usable as a file name; using the folder name")
            name = skill_dir.name
        elif not name:
            warnings.append("frontmatter is missing required field 'name'")
            name = skill_dir.name

        description = frontmatter.get("description")
        if not description:
            warnings.append("frontmatter is missing required field 'description'")
            description = ""
        description = str(description)

        allowed_tools_raw = frontmatter.get("allowed-tools", "")
        tools_allowed = allowed_tools_raw.split() if isinstance(allowed_tools_raw, str) else []

        triggers_raw = frontmatter.get("triggers", [])
        triggers = [str(t) for t in triggers_raw] if isinstance(triggers_raw, list) else []

        status = IngestStatus.UNVERIFIED if warnings else IngestStatus.OK

        return SkillModel(
            skill_id=hashlib.sha256(str(resolved.resolve()).encode("utf-8")).hexdigest(),
            name=name,
            format="skill_md",
            source=SourceInfo(kind="local_path", path=resolved),
            description=description,
            triggers=triggers,
            tools_allowed=tools_allowed,
            dependencies=_parse_dependencies(frontmatter.get("dependencies")),
            body_sections=parse_markdown_sections(body_text),
            assets=_list_assets(skill_dir),
            content_hash=self._content_hash(frontmatter, body_text),
            ingest_status=status,
            ingest_warnings=warnings,
        )

    def write(self, skill: SkillModel, diff: ProposedDiff) -> None:
        resolved = skill.source.path
        raw_text = resolved.read_text(encoding="utf-8")
        newline = "\n" if raw_text.endswith("\n") else ""
        body = render_sections(skill, diff.new_text_by_section).rstrip("\n")
        header = _header_of(raw_text)
        if diff.new_description is not None:
            header = replace_description(header, diff.new_description)
        atomic_write(resolved, f"{header}{body}{newline}")

    def write_full(self, skill: SkillModel, target_path: Path) -> None:
        """Delivers `skill`'s complete current state to `target_path`
        (plan.md §9's "Claude Code global/project" rows), which may not
        exist yet — there is nothing on disk to merge frontmatter from,
        so the frontmatter is built from the model alone.

        `target_path` is resolved by *name*, not `is_dir()` — unlike
        `_resolve_skill_md_path` (used by `read`/`can_handle`, where the
        path always already exists), a brand-new delivery target never
        does, so `Path.is_dir()` would always be False and silently
        treat a skill *directory* as if it were meant to be the literal
        SKILL.md file."""
        resolved = target_path if target_path.name == "SKILL.md" else target_path / "SKILL.md"
        resolved.parent.mkdir(parents=True, exist_ok=True)
        source = skill.source.path
        carried = source.name == "SKILL.md" and source.is_file()
        header = _header_of(source.read_text(encoding="utf-8")) if carried else ""
        if not header:
            built = yaml.safe_dump(_frontmatter_from_model(skill, base={}), sort_keys=False, allow_unicode=True)
            header = f"---\n{built}---\n"
        new_body = render_sections(skill)
        if carried and source.parent.resolve() != resolved.parent.resolve():
            for asset in skill.assets:
                destination = resolved.parent / asset.path
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source.parent / asset.path, destination)
        atomic_write(resolved, f"{header}{new_body.rstrip(chr(10))}\n")

    @staticmethod
    def _resolve_skill_md_path(path: Path) -> Path:
        path = Path(path)
        return path / "SKILL.md" if path.is_dir() else path

    @staticmethod
    def _content_hash(frontmatter: dict, body_text: str) -> str:
        """Hashes the FULL normalized model (frontmatter + body), not
        body alone — see plan.md §4's M1 fix: a body-only hash would let
        a frontmatter-only change race undetected once Apply (P4) uses
        this for its CAS check."""
        canonical = json.dumps({"frontmatter": frontmatter, "body": body_text}, sort_keys=True, default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
