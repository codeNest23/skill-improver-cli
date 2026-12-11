"""Stage 3: Audit — stale-fact (drift) and behavioral-weakness (behavior)
findings against a skill's own declared dependencies/techniques/body; no
tool call, bounded by training knowledge by design (plan.md §5 stage 3).
Not yet implemented — see plan.md §12 (P1)."""

from __future__ import annotations

from datetime import date

from skillimprover import prompts
from skillimprover.gateway import ModelGateway
from skillimprover.models import Finding, FindingCategory, MemoryContext, SkillModel

_FINDINGS_SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category": {"type": "string", "enum": ["drift", "behavior"]},
                    "detail": {"type": "string"},
                    "severity": {"type": "string"},
                    "sections": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["category", "detail", "severity", "sections"],
            },
        },
        "suppressed": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["findings"],
}

_SYSTEM_PROMPT = prompts.load("audit.v1")


class AuditStage:
    """Calls the writer model with the exact structured-output prompt
    from plan.md §5 stage 3. Depends on a ModelGateway (dependency
    inversion), so tests never need a real API key or network access."""

    def __init__(self, gateway: ModelGateway, *, model: str, today: date | None = None, max_body_lines: int | None = None):
        self._gateway = gateway
        self._model = model
        self._today = today
        self.max_body_lines = max_body_lines
        self.last_suppressed: list[str] = []  # reported, so suppression is never silent (plan.md §5 stage 3)

    def audit(self, skill: SkillModel, memory: MemoryContext) -> list[Finding]:
        today = self._today or date.today()
        response = self._gateway.complete_structured(
            model=self._model,
            system=_SYSTEM_PROMPT,
            user=self._build_prompt(skill, memory, today),
            json_schema=_FINDINGS_SCHEMA,
        )
        self.last_suppressed = [str(s) for s in response.get("suppressed", [])]
        findings = self._to_findings(response, skill)
        length = sum(len(s.text.splitlines()) for s in skill.body_sections)
        if self.max_body_lines and length > self.max_body_lines:
            findings.append(
                Finding(FindingCategory.BEHAVIOR, f"body is {length} lines, over the {self.max_body_lines}-line limit", "medium")
            )
        return findings

    def _build_prompt(self, skill: SkillModel, memory: MemoryContext, today: date) -> str:
        dependency_lines = [
            f"- library: {lib.name} {lib.version_constraint or ''}".rstrip()
            for lib in skill.dependencies.libraries
        ] + [f"- technique: {tech.name}" for tech in skill.dependencies.techniques]
        declared = "\n".join(dependency_lines) or "(none explicitly declared)"
        body = "\n\n".join(f"### {s.heading or '(preamble)'} [section id: {s.id}]\n{s.text}" for s in skill.body_sections)
        prior_rejections = "\n".join(str(p) for p in memory.rejected_patterns) or "(none)"
        prior_approvals = "\n".join(str(p) for p in memory.approved_patterns) or "(none)"

        return (
            f"Given this skill's declared dependencies/techniques, body, and prior "
            f"rejected/approved findings in MemoryContext, list (a) facts that may be "
            f"outdated given today's date is {today.isoformat()} and (b) description/"
            f"trigger ambiguity, missing edge cases, length bloat, absent tests — cite "
            f"the exact section id per finding, and skip anything matching a prior "
            f"rejection unless the evidence has changed.\n\n"
            f"Skill name: {skill.name}\n"
            f"Description: {skill.description}\n"
            f"Declared dependencies/techniques:\n{declared}\n\n"
            f"Other files in the skill's folder (their contents are not shown, so do not call one missing "
            f"or assume what it lacks):\n{chr(10).join(skill.files) or '(none)'}\n\n"
            f"Body (by section id):\n{body}\n\n"
            f"MemoryContext.rejected_patterns:\n{prior_rejections}\n\n"
            f"MemoryContext.approved_patterns:\n{prior_approvals}\n"
            + "".join(f"\nStanding constraint from the owner: {note}" for note in memory.user_notes)
            + "\nList anything you skipped because of a prior rejection or constraint in `suppressed`."
        )

    def _to_findings(self, response: dict, skill: SkillModel) -> list[Finding]:
        valid_sections = skill.section_ids()
        findings: list[Finding] = []
        for raw in response.get("findings", []):
            try:
                category = FindingCategory(raw["category"])
            except (KeyError, ValueError):
                continue  # defensively ignore a category outside the schema's own enum
            sections = [s for s in raw.get("sections", []) if s in valid_sections]
            findings.append(
                Finding(
                    category=category,
                    detail=str(raw.get("detail", "")),
                    severity=str(raw.get("severity", "")),
                    sections=sections,
                )
            )
        # MemoryContext suppression (plan.md §5 Memory detail: skip a
        # finding matching a rejected_pattern unless new evidence
        # invalidates it) is a no-op in P1 by construction — nothing
        # before P4 ever populates rejected_patterns, so there is nothing
        # real to match against yet. The matching logic itself belongs
        # here once P4 gives it real data to run against.
        return findings
