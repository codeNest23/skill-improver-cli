"""Stage 3H: Horizon Scan — independent domain research via `web_search`,
not scoped to declared deps, on its own cadence (horizon_scan.cadence_days)
rather than every run; "opportunity" findings (plan.md §5 stage 3H, §7's
Horizon Scan cadence section, §12 P7).

**Cadence gating is not this stage's job.** plan.md §7 gives it to Monitor
(`pipeline/monitor.py`), which queues a scan once
`horizon_scan.cadence_days` has elapsed. The `skillimp horizon-scan`
command scans on demand, ignoring the cadence.
"""

from __future__ import annotations

from skillimprover import prompts
from skillimprover.gateway import GatewayError, ModelGateway
from skillimprover.models import Finding, FindingCategory, MemoryContext, SkillModel
from skillimprover.pipeline.knowledge import KnowledgeRepository

_SCHEMA = {
    "type": "object",
    "properties": {
        "candidates": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "claim": {"type": "string"},
                    "detail": {"type": "string"},
                    "severity": {"type": "string"},
                },
                "required": ["name", "claim", "detail"],
            },
        }
    },
    "required": ["candidates"],
}

_SYSTEM_PROMPT = prompts.load("horizon_scan.v1")


class HorizonScanStage:
    """Calls the writer model, with `web_search` enabled, once per
    skill (not per finding — there is no existing finding yet; this
    stage is what *creates* one). Depends on a ModelGateway
    (dependency inversion) and, optionally, a `KnowledgeRepository` —
    already-known claims about the skill's declared subjects are
    surfaced in the prompt so a scan doesn't "discover" something
    Research already recorded for this skill's own dependencies."""

    def __init__(self, gateway: ModelGateway, *, model: str, max_search_uses: int = 5, knowledge: KnowledgeRepository | None = None):
        self._gateway = gateway
        self._model = model
        self._max_search_uses = max_search_uses
        self._knowledge = knowledge

    def scan(self, skill: SkillModel, memory: MemoryContext) -> list[Finding]:
        if not self._gateway.supports_web_search:
            raise GatewayError("horizon scan needs a provider with web search (anthropic or claude-code)")
        response = self._gateway.complete_structured(
            model=self._model,
            system=_SYSTEM_PROMPT,
            user=self._build_prompt(skill, memory),
            json_schema=_SCHEMA,
            enable_web_search=True,
            max_search_uses=self._max_search_uses,
        )
        return self._to_findings(response)

    def _build_prompt(self, skill: SkillModel, memory: MemoryContext) -> str:
        known = self._known_claims(skill)
        prior_rejections = "\n".join(str(p) for p in memory.rejected_patterns) or "(none)"
        return (
            f"Skill name: {skill.name}\n"
            f"Description: {skill.description}\n"
            f"Already-known claims about this skill's declared subjects (Shared Knowledge "
            f"Repository):\n{known}\n\n"
            f"MemoryContext.rejected_patterns (skip re-proposing one of these unless the "
            f"evidence has genuinely changed):\n{prior_rejections}\n\n"
            "List any opportunity candidates and call record_result with `candidates` "
            "(empty list if nothing materially better was found)."
        )

    def _known_claims(self, skill: SkillModel) -> str:
        if self._knowledge is None:
            return "(Shared Knowledge Repository not configured)"
        names = [lib.name for lib in skill.dependencies.libraries] + [tech.name for tech in skill.dependencies.techniques]
        lines = []
        for name in names:
            entry = self._knowledge.lookup(f"lib:{name}") or self._knowledge.lookup(f"topic:{name}")
            if entry is not None:
                lines.append(f"- {name}: {entry.claim}")
        return "\n".join(lines) or "(none recorded yet)"

    def _to_findings(self, response: dict) -> list[Finding]:
        findings = []
        for raw in response.get("candidates", []):
            if not isinstance(raw, dict) or not raw.get("name") or not raw.get("claim"):
                continue
            findings.append(
                Finding(
                    category=FindingCategory.OPPORTUNITY,
                    detail=str(raw.get("detail", raw["claim"])),
                    severity=str(raw.get("severity", "low")),
                    sections=[],
                    candidate={"name": raw["name"], "claim": raw["claim"]},
                )
            )
        return findings
