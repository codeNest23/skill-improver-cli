"""Deterministic, non-model rules (plan.md §5 stage 7, §10, §11): which paths
are off limits, which edits touch the tool's own controls, and everything that
stops a change from ever being applied without a human."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

from skillimprover.terminal import is_hidden
from skillimprover.models import ChangeType, Evidence, FindingCategory, ProposedDiff, RiskLevel, TestResult

_TIERS = ["security_advisories", "official_docs", "changelogs", "papers", "blogs"]
_RISKS = [RiskLevel.LOW, RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.STRUCTURAL]
_SELF_EDIT = re.compile(
    r"\b(security|autonomy)\.[a-z_]+|^\s*(security|autonomy):|\.skillimprover\b|\.claude/(hooks|settings)|\bskillimprover/", re.M
)
# The floors a change type can never be auto-applied under, whatever a policy says (§6, §7).
_NEVER_AUTO = {ChangeType.FEEDBACK_DERIVED, ChangeType.STRUCTURAL, ChangeType.PIPELINE_SELF_EDIT, ChangeType.ADD_MARKERS}


def path_matches(path: Path, patterns: list[str], root: Path | None = None) -> bool:
    """fnmatch against the path, its project-relative form, and each parent
    (so naming a skill's folder covers the files in it)."""
    path = Path(path).expanduser()
    candidates = [path, *path.parents]
    if root is not None:
        for candidate in list(candidates):
            try:
                candidates.append(candidate.resolve().relative_to(root.resolve()))
            except ValueError:
                pass
    texts = {c.as_posix() for c in candidates}
    # "**/secrets/**" must also match a relative "secrets/x" with nothing before it.
    expanded = [*patterns, *(p[3:] for p in patterns if p.startswith("**/"))]
    return any(fnmatch.fnmatch(text, pattern) or fnmatch.fnmatch(text + "/", pattern) for text in texts for pattern in expanded)


def touches_own_controls(hunk: str) -> bool:
    changed = "\n".join(l[1:] for l in hunk.splitlines() if l[:1] in "+-" and not l.startswith(("+++", "---")))
    return bool(_SELF_EDIT.search(changed))


_URL = re.compile(r"https?://[^\s)\]>'\"`]+")
_RISKY = (
    ("pipes a download into an interpreter",
     re.compile(r"\b(curl|wget|iwr)\b.*\|\s*(sudo(\s+-\S+)*\s+)?((ba|z)?sh|python3?|perl|ruby|node|iex)\b")),
    ("runs a download", re.compile(r"\b(sh|bash|zsh|eval|source|python3?)\b.*(<\(|\$\()\s*(curl|wget)\b")),
    ("downloads and then runs", re.compile(r"\b(curl|wget)\b.*(&&|;)\s*(sudo(\s+-\S+)*\s+)?((ba|z)?sh|source)\b")),
    # A Cyrillic or Greek letter inside a Latin word reads as the real command or address.
    ("mixes alphabets inside a word", re.compile(r"(?=\w*[A-Za-z])(?=\w*[\u0400-\u04ff\u0391\u0392\u0395-\u0397\u0399\u039a\u039c\u039d\u039f\u03a1\u03a4\u03a5\u03a7\u03b1\u03b9\u03bd\u03bf\u03c1\u03c5])\b\w+")),
    ("runs a command when the skill loads", re.compile(r"!`")),
    ("deletes files recursively", re.compile(r"\brm\s+-[a-z]*(r[a-z]*f|f[a-z]*r)")),
)


_INLINE_CODE = re.compile(r"`+([^`\n]+)`+")
def code_in(body: str) -> list[str]:
    """Everything an agent might run as written: fenced and indented blocks,
    inline code and shell prompt lines."""
    found, fence = [], None
    for line in body.split("\n"):
        stripped = line.strip()
        marker = stripped[:3] if stripped.startswith(("```", "~~~")) else None
        if marker and fence in (None, marker):
            fence = None if fence else marker
            found.append(stripped)
        elif fence or line.startswith(("    ", "\t")) or stripped.startswith("$ "):
            found.append(line)
        else:
            found.extend(_INLINE_CODE.findall(line))
    return found


def only_versions_changed(old_body: str, new_body: str, dependencies: list[str]) -> bool:
    """True if the only differences are higher version numbers for libraries the
    skill declares. A number on its own can be a limit, a dose or an address."""
    if not dependencies:
        return False
    names = "|".join(sorted(map(re.escape, dependencies), key=len, reverse=True))
    # "pypdf==3.1", "pypdf@3.1.0" or, in prose, "pypdf v3.1" and "pypdf 3.1.0". A bare
    # "requests 3" or "requests 0.5" is ordinary English, so it goes to a person.
    version = re.compile(
        rf"(?<![\w./-])((?:{names})(?:(?:==|>=|~=|\^|@)v?(?=\d+\.\d)|\s+v(?=\d+\.\d)|\s+(?=\d+\.\d+\.\d)))"
        r"(\d+(?:\.\d+){1,2})(?![\w/%-]|[.,]\w)",
        re.IGNORECASE,
    )
    old, new = old_body.rstrip("\n").split("\n"), new_body.rstrip("\n").split("\n")
    if old == new or len(old) != len(new):
        return False
    lead = ""  # "Never install:" above a list covers the lines under it
    for before, after in zip(old, new):
        if before.rstrip().endswith(":"):
            lead = before
        elif not before.strip().startswith(("-", "*")):
            lead = ""
        if before == after:
            continue
        # In "never install x 2.0" a new number changes what is forbidden.
        forbids = re.search(r"(?i)\b(never|not|avoid|without|except|vulnerable|below|older)\b|n['\u2019]t\b", f"{lead} {before}")
        if forbids or "://" in before + after or version.sub("\\1\0", before) != version.sub("\\1\0", after):
            return False
        for was, now in zip(version.findall(before), version.findall(after)):
            if [int(n) for n in now[1].split(".")] < [int(n) for n in was[1].split(".")]:
                return False
    return True


def risky_additions(old_body: str, new_body: str) -> list[str]:
    """What an edit brings in that a person should look at twice. The writer
    reads web pages, so an instruction planted in one can reach the diff. A
    prompt for the approver, not a security scanner."""
    old_lines = set(old_body.split("\n"))
    added = "\n".join(line for line in new_body.split("\n") if line not in old_lines)
    flags = [f"adds a new link: {url}" for url in sorted(set(_URL.findall(added)) - set(_URL.findall(old_body)))]
    # Whatever it looks like: a command written to slip past the patterns below is still code.
    if code_in(old_body) != code_in(new_body):
        flags.append("changes code or a command")
    if any(is_hidden(added, i) for i in range(len(added))):
        flags.append("contains invisible characters")
    return flags + [label for label, pattern in _RISKY if pattern.search(added)]


def raise_one_tier(risk: RiskLevel) -> RiskLevel:
    return _RISKS[min(_RISKS.index(risk) + 1, len(_RISKS) - 1)]


def tier_at_least(evidence: list[Evidence], floor: str) -> bool:
    return any(e.source_tier in _TIERS and _TIERS.index(e.source_tier) <= _TIERS.index(floor) for e in evidence)


def auto_apply_blockers(
    diff: ProposedDiff,
    result: TestResult,
    evidence: list[Evidence],
    risk: RiskLevel,
    guards: dict,
    *,
    body_lines: int,
) -> list[str]:
    """Why this change needs a human. Empty means a policy rule may be
    matched against it; it does not mean it is approved."""
    blockers = []
    if diff.change_type in _NEVER_AUTO:
        blockers.append(f"change_type {diff.change_type.value} is never auto-applied")
    if diff.unsupported:
        blockers.append("no evidence is linked")
    blockers.extend(diff.risk_flags)
    if diff.new_description is not None:
        blockers.append("changes the description, which decides when the skill is used")
    if diff.source_check == "unreadable":
        blockers.append("no cited page could be opened to check the change against")
    # Any sentence in a skill can be an instruction, so no list of bad ones is enough.
    if guards.get("auto_apply_scope", "versions") != "any" and not (
        diff.version_only and diff.change_type is ChangeType.DEPENDENCY_VERSION
    ):
        blockers.append("only version-number updates are applied without a person (quality_guards.auto_apply_scope)")
    if not diff.touched_sections_valid:
        blockers.append("edit leaks outside touched_sections")
    if diff.exceeds_size_guard:
        blockers.append("diff exceeds the size guard")
    if result.status != "ok":
        blockers.append("test harness error")
    if result.coverage_of_touched_sections < guards["min_test_coverage_for_auto_apply"]:
        blockers.append("touched sections lack test coverage")
    if not result.tests_confirmed:
        blockers.append("tests were generated and never confirmed by a person")
    if result.advisory_only:
        blockers.append("subjective skill: judge scores are advisory only")
    if result.new_score < result.old_score or result.held_out_pass is False or result.verdict == "worse":
        blockers.append("the change tested worse than the current text")
    if result.regression_vs_history:
        blockers.append("scores below the best historical baseline")
    minimum = guards[
        "min_evidence_per_opportunity_finding"
        if diff.finding.category is FindingCategory.OPPORTUNITY
        else "min_evidence_per_drift_finding"
    ]
    if len(evidence) < minimum:
        blockers.append(f"fewer than {minimum} piece(s) of evidence")
    floor = guards["evidence_tier_floor_by_risk"].get(risk.value, "official_docs")
    if not tier_at_least(evidence, floor):
        blockers.append(f"no evidence at tier {floor} or better for a {risk.value}-risk change")
    if body_lines > guards["max_skill_body_lines"]:
        blockers.append("skill body exceeds max_skill_body_lines")
    return blockers
