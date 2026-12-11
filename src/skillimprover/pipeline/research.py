"""Stage 4: Research — evidence gathering/tiering for every finding
category (drift, behavior, opportunity, feedback), Shared Knowledge
Repository reuse-before-search, trusted_domains authenticity downgrade,
self_evident classification for behavior findings with no external claim
to cite (plan.md §5 stage 4, §7's Shared Knowledge Repository, §12 P7).

P2 implemented drift and behavior findings with real `web_search`-backed
evidence gathering and the `trusted_domains` authenticity check,
researching fresh every time. P7 adds: the Shared Knowledge Repository's
cross-skill cache/reuse layer (check-before-search, TTL/soft-revalidation,
`knowledge_reused` bookkeeping) and Version Intelligence's integration
for dependency-version findings specifically. Both are optional
constructor dependencies — omitting them reproduces P2's exact prior
behavior (always-fresh research, no version recommendation), so nothing
about this stage's existing, tested call shape changed for a caller that
doesn't opt in.

**Subject-key determination, stated plainly since it's a real
heuristic, not a guarantee:** a finding is treated as "about" one of a
skill's declared dependencies/techniques if that name is mentioned in
`finding.detail`'s own text (the same mention-matching
`_policed_source_tier` already uses for `trusted_domains`) — or, for an
`opportunity` finding, its own `candidate.name` is used directly, which
is exact rather than text-matched. A finding with no determinable
subject (most `behavior` findings) never touches the knowledge
repository at all — unchanged from P2's always-fresh behavior, by
construction, not by an added special case.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from urllib.parse import urlparse

from skillimprover import prompts
from skillimprover.gateway import ModelGateway
from skillimprover.models import (
    Evidence,
    EvidenceStatus,
    Finding,
    FindingCategory,
    KnowledgeConfidence,
    ResearchResult,
    SkillModel,
)
from skillimprover.pipeline.knowledge import KnowledgeRepository, tier_meets_floor
from skillimprover.pipeline.version_intelligence import VersionIntelligenceStage
from skillimprover.urls import is_web_url

_EVIDENCE_SCHEMA = {
    "type": "object",
    "properties": {
        "evidence_status": {"type": "string", "enum": ["researched", "no_evidence", "self_evident"]},
        "evidence": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "source_published_at": {"type": ["string", "null"]},
                    "claim": {"type": "string"},
                    "source_tier": {
                        "type": "string",
                        "enum": ["security_advisories", "official_docs", "changelogs", "papers", "blogs"],
                    },
                    "confidence": {"type": "string"},
                },
                "required": ["url", "claim", "source_tier", "confidence"],
            },
        },
    },
    "required": ["evidence_status", "evidence"],
}

# F8 (plan.md §2) — the two sources a `behavior` finding is checked
# against before it's allowed to resolve to `self_evident`.
_SKILL_MD_SPEC_URL = "https://agentskills.io/specification"
_ANTHROPIC_AUTHORING_GUIDE_URL = (
    "https://claude.com/resources/guides/the-complete-guide-to-building-skills-for-claude/planning-and-design"
)

_SYSTEM_PROMPT = prompts.load("research.v1")


class ResearchStage:
    """Calls the writer model, with `web_search` enabled, once per
    finding — unless the Shared Knowledge Repository (P7) already has a
    sufficiently fresh, sufficiently-tiered entry for that finding's
    subject, in which case the call is skipped entirely and the cached
    evidence is reused. Depends on a ModelGateway (dependency
    inversion) — tests never need a real API key or network access."""

    def __init__(
        self,
        gateway: ModelGateway,
        *,
        model: str,
        trusted_domains: dict[str, list[str]],
        max_search_uses: int = 5,
        knowledge: KnowledgeRepository | None = None,
        version_intelligence: VersionIntelligenceStage | None = None,
        reuse_evidence_tier_floor: str = "blogs",
        source_priority: list[str] | None = None,
        max_sources: int | None = None,
    ):
        self._source_priority = source_priority or ["security_advisories", "official_docs", "changelogs", "papers", "blogs"]
        self._max_sources = max_sources
        self._gateway = gateway
        self._model = model
        self._trusted_domains = trusted_domains
        self._max_search_uses = max_search_uses
        self._knowledge = knowledge
        self._version_intelligence = version_intelligence
        self._reuse_evidence_tier_floor = reuse_evidence_tier_floor

    def research(self, skill: SkillModel, findings: list[Finding]) -> list[ResearchResult]:
        return [self._research_one(skill, finding) for finding in findings]

    def _research_one(self, skill: SkillModel, finding: Finding) -> ResearchResult:
        subject_key, dependency_name = self._subject_key(skill, finding)
        result = self._gather_evidence(skill, finding, subject_key)
        if dependency_name and self._version_intelligence is not None:
            current_version = next(
                (lib.version_constraint for lib in skill.dependencies.libraries if lib.name == dependency_name), None
            )
            recommendation = self._version_intelligence.recommend(dependency_name, current_version, finding)
            result = ResearchResult(
                finding=result.finding, status=result.status, evidence=result.evidence,
                knowledge_reused=result.knowledge_reused, version_recommendation=recommendation,
            )
        return result

    def _gather_evidence(self, skill: SkillModel, finding: Finding, subject_key: str | None) -> ResearchResult:
        if subject_key is None or self._knowledge is None:
            return self._research_fresh(skill, finding)

        entry = self._knowledge.lookup(subject_key)
        if entry is None or self._knowledge.is_expired(entry):
            return self._research_and_record(skill, finding, subject_key)

        second_time_provisional = entry.confidence is KnowledgeConfidence.PROVISIONAL and skill.name not in entry.verified_by_skills and entry.verified_by_skills
        needs_revalidation = self._knowledge.needs_soft_revalidation(entry) or second_time_provisional
        if needs_revalidation:
            return self._research_and_record(skill, finding, subject_key)

        if not tier_meets_floor(entry.evidence, self._reuse_evidence_tier_floor):
            return self._research_and_record(skill, finding, subject_key)

        self._knowledge.mark_reused(subject_key, skill.name)
        status = EvidenceStatus.RESEARCHED if entry.evidence else EvidenceStatus.NO_EVIDENCE
        return ResearchResult(finding=finding, status=status, evidence=list(entry.evidence), knowledge_reused=True)

    def _research_and_record(self, skill: SkillModel, finding: Finding, subject_key: str) -> ResearchResult:
        if not self._gateway.supports_web_search:
            return self._research_fresh(skill, finding)  # and leave the cache as it is
        result = self._research_fresh(skill, finding)
        confidence = self._knowledge.confidence_for(len(result.evidence))
        self._knowledge.record(subject_key, finding.detail, result.evidence, confidence, skill.name)
        return result

    def _subject_key(self, skill: SkillModel, finding: Finding) -> tuple[str | None, str | None]:
        """Returns `(subject_key, dependency_name)` — `dependency_name`
        is set only when the subject is a declared *library* (not a
        technique), since that's specifically what Version Intelligence
        (stage 4V) needs; `subject_key` covers both, for the knowledge
        repository."""
        if finding.category is FindingCategory.OPPORTUNITY and finding.candidate:
            return f"topic:{finding.candidate['name']}", None

        for lib in skill.dependencies.libraries:
            if lib.name.lower() in finding.detail.lower():
                return f"lib:{lib.name}", lib.name
        for tech in skill.dependencies.techniques:
            if tech.name.lower() in finding.detail.lower():
                return f"topic:{tech.name}", None
        return None, None

    def _research_fresh(self, skill: SkillModel, finding: Finding) -> ResearchResult:
        if not self._gateway.supports_web_search:
            # Without search a model can only invent URLs, so it is not asked.
            return ResearchResult(finding=finding, status=EvidenceStatus.NO_EVIDENCE)
        response = self._gateway.complete_structured(
            model=self._model,
            system=_SYSTEM_PROMPT,
            user=self._build_prompt(skill, finding),
            json_schema=_EVIDENCE_SCHEMA,
            enable_web_search=True,
            max_search_uses=self._max_search_uses,
        )
        return self._to_result(finding, response, skill)

    def _build_prompt(self, skill: SkillModel, finding: Finding) -> str:
        dependency_names = ", ".join(lib.name for lib in skill.dependencies.libraries) or "(none declared)"
        technique_names = ", ".join(tech.name for tech in skill.dependencies.techniques) or "(none declared)"
        cited_sections = "\n\n".join(
            f"### [section id: {s.id}]\n{s.text}" for s in skill.body_sections if s.id in finding.sections
        ) or "(finding cited no section)"

        return (
            f"Skill: {skill.name}\n"
            f"Finding category: {finding.category.value}\n"
            f"Finding severity: {finding.severity}\n"
            f"Finding detail: {finding.detail}\n"
            f"Declared dependencies: {dependency_names}\n"
            f"Declared techniques: {technique_names}\n"
            f"Cited section(s):\n{cited_sections}\n\n"
            "Research this finding and call record_result with evidence_status and evidence."
        )

    def _to_result(self, finding: Finding, response: dict, skill: SkillModel) -> ResearchResult:
        try:
            status = EvidenceStatus(response["evidence_status"])
        except (KeyError, ValueError):
            status = EvidenceStatus.NO_EVIDENCE  # a malformed status defensively degrades, never crashes the run

        retrieved_at = datetime.now(timezone.utc).isoformat()
        evidence = [
            self._to_evidence(raw, skill, retrieved_at, finding)
            for raw in response.get("evidence", [])
            if isinstance(raw, dict) and is_web_url(raw.get("url")) and raw.get("claim")
        ]
        rank = {tier: i for i, tier in enumerate(self._source_priority)}
        evidence = sorted(evidence, key=lambda e: rank.get(e.source_tier, len(rank)))[: self._max_sources]
        if not evidence and status == EvidenceStatus.RESEARCHED:
            status = EvidenceStatus.NO_EVIDENCE  # "researched" with nothing to show is not a real finding of evidence

        return ResearchResult(finding=finding, status=status, evidence=evidence)

    def _to_evidence(self, raw: dict, skill: SkillModel, retrieved_at: str, finding: Finding) -> Evidence:
        source_tier = self._policed_source_tier(
            raw["url"], f"{raw['claim']}\n{finding.detail}", raw.get("source_tier", "blogs"), skill
        )
        return Evidence(
            url=raw["url"],
            retrieved_at=retrieved_at,
            claim=raw["claim"],
            source_tier=source_tier,
            confidence=str(raw.get("confidence", "")),
            source_published_at=raw.get("source_published_at"),
        )

    def _policed_source_tier(self, url: str, claim: str, claimed_tier: str, skill: SkillModel) -> str:
        """plan.md §5 stage 4's trusted_domains check: a claimed
        `official_docs` tier for a *named, pinned* dependency is only
        honored if the URL actually matches that dependency's canonical
        domain(s); otherwise it's downgraded to `blogs`. A subject with
        no `trusted_domains` entry still tiers on the model's own
        say-so — the documented, narrower residual risk (plan.md §16).

        The subject a piece of evidence concerns is identified by
        checking which declared dependency/technique name appears in its
        own `claim` text — not just "any declared dependency this skill
        happens to have" — so evidence about dependency A is never
        policed against dependency B's pinned domain just because B also
        has a `trusted_domains` entry."""
        if claimed_tier != "official_docs":
            return claimed_tier

        declared_names = [lib.name for lib in skill.dependencies.libraries] + [
            tech.name for tech in skill.dependencies.techniques
        ]
        mentioned_names = [name for name in declared_names if name.lower() in claim.lower()]
        if not mentioned_names:
            return claimed_tier  # this evidence isn't about a named, pinnable dependency — nothing to police

        pinned = [self._trusted_domains[name] for name in mentioned_names if name in self._trusted_domains]
        if not pinned:
            return claimed_tier  # nothing pinned for these subjects (residual risk)
        matches = any(self._url_is_under(url, domain) for domains in pinned for domain in domains)
        return "official_docs" if matches else "blogs"

    @staticmethod
    def _url_is_under(url: str, domain: str) -> bool:
        """The same host (or `www.` of it) and a path under `domain`'s. Other
        subdomains count only for "*.example.com": many sites hand them out."""
        parsed = urlparse(url)
        wildcard = domain.startswith("*.")
        domain = domain[2:] if wildcard else domain
        trusted = urlparse(domain if "://" in domain else f"https://{domain}")
        host, trusted_host = (parsed.hostname or ""), (trusted.hostname or "")
        if parsed.scheme not in ("http", "https") or parsed.username or not trusted_host:
            return False
        if host not in (trusted_host, f"www.{trusted_host}") and not (wildcard and host.endswith("." + trusted_host)):
            return False
        # Servers decode %2e and %2f, so a literal comparison can be walked out of.
        if re.search(r"%(2e|2f|5c)|\\", parsed.path, re.IGNORECASE) or ".." in parsed.path.split("/"):
            return False
        path = trusted.path.rstrip("/")
        return not path or parsed.path == path or parsed.path.startswith(path + "/")
