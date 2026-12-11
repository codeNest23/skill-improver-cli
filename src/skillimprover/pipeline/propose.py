"""Stage 5: Propose — smallest evidence-linked diff, declaring
touched_sections exactly; self_evident/no_evidence findings still produce
an `unsupported`-tagged diff rather than being silently skipped (plan.md
§5 stage 5, §4's Knowledge preservation rule). Not yet implemented — see
plan.md §12 (P3)."""

from __future__ import annotations

import dataclasses
import difflib

from skillimprover import prompts, sources
from skillimprover.gateway import ModelGateway
from skillimprover.models import (
    ChangeType,
    Evidence,
    Finding,
    FindingCategory,
    MemoryContext,
    ProposedDiff,
    RiskLevel,
    SkillModel,
    TestCase,
    VersionRecommendation,
)
from skillimprover.pipeline.guards import only_versions_changed, raise_one_tier, risky_additions, touches_own_controls

_PROPOSE_SCHEMA = {
    "type": "object",
    "properties": {
        "touched_sections": {"type": "array", "items": {"type": "string"}},
        "new_text_by_section": {"type": "object", "additionalProperties": {"type": "string"}},
        "new_description": {"type": ["string", "null"]},
        "reason": {"type": "string"},
        "evidence_ids": {"type": "array", "items": {"type": "integer"}},
        "risk_level": {"type": "string", "enum": [r.value for r in RiskLevel]},
        "change_type": {"type": "string", "enum": [c.value for c in ChangeType]},
    },
    "required": ["touched_sections", "new_text_by_section", "reason", "evidence_ids", "risk_level", "change_type"],
}

_SYSTEM_PROMPT = prompts.load("propose.v1")


class ProposeStage:
    """One call per finding. Depends on a ModelGateway (dependency
    inversion) — tests never need a real API key or network access."""

    def __init__(self, gateway: ModelGateway, *, model: str, max_diff_lines: int, max_diff_lines_structural: int, section_scope_slack_lines: int,
                 page_reader=None):
        self._gateway = gateway
        self._model = model
        self._max_diff_lines = max_diff_lines
        self._max_diff_lines_structural = max_diff_lines_structural
        self._slack = section_scope_slack_lines
        self._page_reader = page_reader  # url -> visible text or None; None turns the source check off

    def propose(
        self,
        skill: SkillModel,
        finding: Finding,
        evidence: list[Evidence],
        *,
        memory: MemoryContext,
        visible_tests: list[TestCase] | None = None,
        prior_feedback: str | None = None,
        version_recommendation: VersionRecommendation | None = None,
    ) -> ProposedDiff:
        prompt = self._build_prompt(skill, finding, evidence, memory, visible_tests, prior_feedback)
        if version_recommendation is not None:
            prompt += (
                f"\nVersion decision (made from release evidence, follow it): {version_recommendation.chosen} — "
                f"{version_recommendation.rationale}\n"
            )
            if version_recommendation.chosen == "unverified":
                prompt += "Do not change any pinned version.\n"
        response = self._gateway.complete_structured(
            model=self._model, system=_SYSTEM_PROMPT, user=prompt, json_schema=_PROPOSE_SCHEMA
        )
        diff = self._to_proposed_diff(skill, finding, evidence, response)
        if version_recommendation is not None and version_recommendation.risk_level_elevated:
            diff = dataclasses.replace(diff, risk_level=raise_one_tier(diff.risk_level))
        rejected = next((p for p in reversed(memory.rejected_patterns) if p.hunk_shape == diff.shape()), None)
        if rejected is not None:
            diff = dataclasses.replace(diff, repeat_of=f"rejected {rejected.rejected_at[:10]}: {rejected.reason}")
        return diff

    def _build_prompt(
        self,
        skill: SkillModel,
        finding: Finding,
        evidence: list[Evidence],
        memory: MemoryContext,
        visible_tests: list[TestCase] | None,
        prior_feedback: str | None,
    ) -> str:
        evidence_lines = "\n".join(
            f"Evidence {i}: [{e.source_tier}] {e.claim} ({e.url})" for i, e in enumerate(evidence)
        ) or "(no evidence available for this finding)"
        cited_sections = "\n\n".join(
            f"### [section id: {s.id}]\n{s.text}" for s in skill.body_sections if s.id in finding.sections or (
                not finding.sections and finding.category in (FindingCategory.FEEDBACK, FindingCategory.OPPORTUNITY)
            )  # these two can arrive with no section, and the writer needs valid ids to name
        ) or "(finding cited no section)"
        prior_rejections = "\n".join(str(p) for p in memory.rejected_patterns) or "(none)"
        # held-out withholding (plan.md §8): `visible_tests` never includes the held-out slice —
        # this is the only place a prior iteration's test content could leak into a later Propose
        # call, and it only ever receives what Test (stage 6) explicitly marked visible.
        visible_test_lines = "\n".join(f"- {t.input}" for t in (visible_tests or [])) or "(none yet)"

        prompt = (
            f"Skill: {skill.name}\n"
            f"Finding category: {finding.category.value}\n"
            f"Finding detail: {finding.detail}\n"
            f"Cited section(s):\n{cited_sections}\n\n"
            f"Name sections by these ids exactly: {', '.join(sorted(skill.section_ids()))}\n\n"
            f"Current description: {skill.description}\n"
            "Set new_description (one line) only if the finding is about the description or when the skill "
            "should be used; otherwise leave it out and edit sections.\n\n"
            f"Evidence:\n{evidence_lines}\n\n"
            f"Existing confirmed behavior not to break:\n{visible_test_lines}\n\n"
            f"MemoryContext.rejected_patterns:\n{prior_rejections}\n"
        )
        if memory.user_notes:
            prompt += "\nStanding constraints from the skill's owner:\n" + "\n".join(f"- {n}" for n in memory.user_notes) + "\n"
        if prior_feedback:
            prompt += f"\nPrior attempt's judge feedback (refine toward this, don't restart):\n{prior_feedback}\n"
        return prompt

    def _to_proposed_diff(
        self, skill: SkillModel, finding: Finding, evidence: list[Evidence], response: dict
    ) -> ProposedDiff:
        by_id = {s.id: s for s in skill.body_sections}
        touched_sections = list(dict.fromkeys(
            found for name in response.get("touched_sections", []) if (found := self._section_id(name, skill))
        ))
        change = self._safe_enum(ChangeType, response.get("change_type"), default=ChangeType.STRUCTURAL)
        new_text_by_section = {}
        for name, text in response.get("new_text_by_section", {}).items():
            section_id = self._section_id(name, skill)
            if section_id is None or not isinstance(text, str):
                continue
            old = by_id[section_id].text
            if text.rstrip("\n") == old.rstrip("\n"):
                continue  # echoed back: not a change
            # Smaller models send the body without its heading; that must not delete the heading.
            keeps_structure = change not in (ChangeType.DELETION, ChangeType.STRUCTURAL)
            if by_id[section_id].heading and keeps_structure and text.strip() and not text.lstrip().startswith("#"):
                text = old.splitlines()[0] + "\n" + text.lstrip("\n")
            new_text_by_section[section_id] = text.rstrip("\n") + old[len(old.rstrip("\n")):]
        evidence_ids = [i for i in response.get("evidence_ids", []) if isinstance(i, int) and 0 <= i < len(evidence)]
        risk_level = self._safe_enum(RiskLevel, response.get("risk_level"), default=RiskLevel.HIGH)
        change_type = self._safe_enum(ChangeType, response.get("change_type"), default=ChangeType.STRUCTURAL)
        if finding.category is FindingCategory.FEEDBACK:
            change_type = ChangeType.FEEDBACK_DERIVED  # set by provenance, never by the writer's own claim (§7)

        description = response.get("new_description")
        description = " ".join(description.split()) if isinstance(description, str) else ""
        if skill.format != "skill_md" or not 0 < len(description) <= 1024 or description == " ".join(skill.description.split()):
            description = None

        hunk, leaked_line_count = self._build_hunk(skill, new_text_by_section, touched_sections)
        if description is not None:
            header = f"--- SKILL.md\n+++ SKILL.md\n@@ frontmatter @@\n-description: {' '.join(skill.description.split())}\n"
            hunk = f"{header}+description: {description}\n{hunk}"
        # Test coverage is measured on what actually changed, not on what the writer says.
        changed = [sid for sid, text in new_text_by_section.items() if text != by_id[sid].text]
        undeclared = [sid for sid in changed if sid not in touched_sections]
        touched_sections = [*touched_sections, *undeclared]
        if touches_own_controls(hunk):
            change_type, risk_level = ChangeType.PIPELINE_SELF_EDIT, max(
                (risk_level, RiskLevel.HIGH), key=list(RiskLevel).index
            )
        touched_sections_valid = leaked_line_count <= self._slack
        ceiling = self._max_diff_lines_structural if change_type is ChangeType.STRUCTURAL else self._max_diff_lines
        exceeds_size_guard = self._diff_line_count(hunk) > ceiling

        old_body = "\n".join([skill.description, *(s.text for s in skill.body_sections)])
        new_body = "\n".join([
            skill.description if description is None else description,
            *(new_text_by_section.get(s.id, s.text) for s in skill.body_sections),
        ])
        flags = risky_additions(old_body, new_body)
        source_check = None
        if self._page_reader is not None and evidence_ids and hunk:
            terms = sources.introduced_terms(old_body, new_body)
            source_check, missing = sources.check(terms, [evidence[i].url for i in evidence_ids], self._page_reader)
            if missing:
                flags.append(f"uses {', '.join(missing[:4])}, which is on none of the cited pages")
        if undeclared:
            flags.append(f"changes a section it did not declare: {', '.join(undeclared)}")
        if flags:
            risk_level = max((risk_level, RiskLevel.HIGH), key=list(RiskLevel).index)

        return ProposedDiff(
            risk_flags=tuple(flags),
            source_check=source_check,
            new_description=description,
            version_only=description is None
            and only_versions_changed(old_body, new_body, [lib.name for lib in skill.dependencies.libraries]),
            sources=tuple((evidence[i].url, evidence[i].claim) for i in evidence_ids),
            finding=finding,
            hunk=hunk,
            touched_sections=touched_sections,
            reason=str(response.get("reason", "")),
            evidence_ids=evidence_ids,
            risk_level=risk_level,
            change_type=change_type,
            new_text_by_section=new_text_by_section,
            unsupported=not evidence_ids,
            touched_sections_valid=touched_sections_valid,
            exceeds_size_guard=exceeds_size_guard,
        )

    @staticmethod
    def _section_id(name, skill: SkillModel) -> str | None:
        """The id itself, or an unambiguous heading or "[section id: x]" label."""
        if not isinstance(name, str):
            return None
        wanted = name.strip().strip("[]").removeprefix("section id:").strip()
        if wanted in skill.section_ids():
            return wanted
        title = wanted.lstrip("#").strip().lower()
        matches = [s.id for s in skill.body_sections if s.heading and s.heading.lower() == title]
        return matches[0] if len(matches) == 1 else None

    def _build_hunk(
        self, skill: SkillModel, new_text_by_section: dict[str, str], declared_sections: list[str]
    ) -> tuple[str, int]:
        """Reconstructs the full old/new body from body_sections (they
        were parsed as contiguous, non-overlapping line ranges, so
        joining them back in order reconstructs the original file), then
        diffs mechanically — the model writes replacement *text*, never
        a hand-formatted diff, so the hunk is never trusted from the
        model directly (plan.md §4: "enforced in code ... not left to
        the writer model's compliance"). Also counts changed lines
        belonging to a section that was modified but never declared in
        `touched_sections` — `section_scope_slack_lines` (plan.md §11)
        tolerates a *small number of such leaked lines*, not an entire
        extra section regardless of its size."""
        ordered_sections = sorted(skill.body_sections, key=lambda s: s.line_range[0])
        old_lines: list[str] = []
        new_lines: list[str] = []
        leaked_line_count = 0
        for section in ordered_sections:
            old_text = section.text
            new_text = new_text_by_section.get(section.id, old_text)
            old_lines.extend(old_text.splitlines())
            new_lines.extend(new_text.splitlines())
            if new_text != old_text and section.id not in declared_sections:
                leaked_line_count += self._changed_line_count(old_text, new_text)

        diff = difflib.unified_diff(
            [line + "\n" for line in old_lines],
            [line + "\n" for line in new_lines],
            fromfile="SKILL.md",
            tofile="SKILL.md",
        )
        return "".join(diff), leaked_line_count

    @staticmethod
    def _changed_line_count(old_text: str, new_text: str) -> int:
        section_diff = difflib.unified_diff(old_text.splitlines(), new_text.splitlines())
        return sum(1 for line in section_diff if line.startswith(("+", "-")) and not line.startswith(("+++", "---")))

    @staticmethod
    def _diff_line_count(hunk: str) -> int:
        return sum(
            1
            for line in hunk.splitlines()
            if (line.startswith("+") or line.startswith("-")) and not line.startswith(("+++", "---"))
        )

    @staticmethod
    def _safe_enum(enum_cls, value, *, default):
        try:
            return enum_cls(value)
        except ValueError:
            return default
