"""`skillimp lint`: checks a SKILL.md against the Agent Skills specification
(https://agentskills.io/specification) with no model, key or network.

`spec` is the portable standard. `claude-code` accepts what Claude Code does:
name and description are optional and it has frontmatter keys of its own.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

from skillimprover.adapters.skill_md import _split_frontmatter

PROFILES = ("spec", "claude-code")
_NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
_SPEC_KEYS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
_LINK = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)<>\s]+)>?[^)]*\)")
_CODE = re.compile(r"^(```|~~~).*?^\1\s*$|`[^`\n]*`", re.MULTILINE | re.DOTALL)


@dataclass(frozen=True)
class Problem:
    path: str
    level: str  # error | warning
    rule: str
    message: str


def lint(skill_md: Path, profile: str = "spec") -> list[Problem]:
    found: list[Problem] = []

    def report(level: str, rule: str, message: str) -> None:
        found.append(Problem(str(skill_md), level, rule, message))

    try:
        raw = skill_md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        report("error", "unreadable", str(exc))
        return found
    frontmatter, body, problems = _split_frontmatter(raw)
    if problems:
        report("error", "frontmatter", problems[0])
        return found

    strict = profile == "spec"
    missing = "error" if strict else "warning"
    name = frontmatter.get("name")
    if not name:
        report(missing, "name-missing", "frontmatter has no 'name'")
    else:
        name = str(name)
        if len(name) > 64 or not _NAME.fullmatch(name):
            report("error", "name-format", f"name {name!r} must be 1-64 lowercase letters, digits and single hyphens")
        elif name != skill_md.resolve().parent.name:
            report(missing, "name-folder", f"name {name!r} does not match its folder {skill_md.resolve().parent.name!r}")

    description = frontmatter.get("description")
    if not description:
        report(missing, "description-missing", "frontmatter has no 'description'")
    elif len(str(description)) > 1024:
        report("error", "description-length", f"description is {len(str(description))} characters; the limit is 1024")

    compatibility = frontmatter.get("compatibility")
    if compatibility is not None and not 1 <= len(str(compatibility)) <= 500:
        report("error", "compatibility-length", "compatibility must be 1-500 characters")
    metadata = frontmatter.get("metadata")
    if metadata is not None and not (isinstance(metadata, dict) and all(isinstance(v, str) for v in metadata.values())):
        report("warning", "metadata-type", "metadata should map strings to strings")
    if strict:
        for key in sorted(set(map(str, frontmatter)) - _SPEC_KEYS):
            report("warning", "unknown-key", f"'{key}' is not in the specification; some clients reject it")

    lines = len(body.splitlines())
    if lines > 500:
        report("warning", "body-length", f"body is {lines} lines; the advice is under 500")

    folder = skill_md.parent
    for target in dict.fromkeys(_LINK.findall(_CODE.sub("", body))):
        relative = unquote(target.split("#")[0])
        placeholder = relative.lower() in ("url", "link", "path", "...")  # "[Title](URL)" in an example
        if not relative or placeholder or "://" in target or target.startswith(("mailto:", "/", "~", "$", "{")):
            continue
        if not (folder / relative).exists():
            report("warning", "broken-link", f"links to {relative!r}, which does not exist")
    return found
