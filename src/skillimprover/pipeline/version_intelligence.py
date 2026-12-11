"""Stage 4V: Version Intelligence — latest-vs-second-latest decision rule
for a pinned dependency version (security advisory override, known-issue
check, maturity-age check, insufficient-evidence fallback to `unverified`)
(plan.md §5 stage 4V, §7's Version Intelligence decision rule, §12 P7).

Invoked by `ResearchStage` (stage 4) only for a `drift`/`opportunity`
finding that mentions one of the skill's declared dependency names —
the same mention-matching heuristic `ResearchStage._policed_source_tier`
already uses for `trusted_domains`, reused here rather than inventing a
second way to decide "is this finding about a named, pinned
dependency." The 5-rule decision tree itself is applied in plain Python
against what the model *reports finding* — never decided by the model
directly, the same deterministic-floor discipline `ApprovalStage.
floor_risk_level` (P4) already established for risk_level.
"""

from __future__ import annotations

from datetime import datetime, timezone

from skillimprover import prompts
from skillimprover.gateway import ModelGateway
from skillimprover.models import Evidence, Finding, VersionRecommendation
from skillimprover.urls import is_web_url

_HIGH_SEVERITY = {"critical", "high"}
_ADVISORY_GRADE_TIERS = {"security_advisories", "official_docs"}  # plan.md §7 rule 1: "a CVE/advisory, not a blog"

_SCHEMA = {
    "type": "object",
    "properties": {
        "latest_version": {"type": ["string", "null"]},
        "latest_age_days": {"type": ["number", "null"]},
        "latest_known_issues": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"severity": {"type": "string"}, "detail": {"type": "string"}},
                "required": ["severity", "detail"],
            },
        },
        "security_advisory": {
            "type": ["object", "null"],
            "properties": {
                "severity": {"type": "string"},
                "affects_up_to_second_latest": {"type": "boolean"},
                "fixed_only_in_latest": {"type": "boolean"},
                "detail": {"type": "string"},
                "source_tier": {"type": "string"},
            },
        },
        "second_latest_version": {"type": ["string", "null"]},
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
    "required": ["evidence"],
}

_SYSTEM_PROMPT = prompts.load("version_intelligence.v1")


class VersionIntelligenceStage:
    """Depends on a ModelGateway (dependency inversion) — tests never
    need a real API key or network access."""

    def __init__(self, gateway: ModelGateway, *, model: str, min_latest_age_days: int, max_search_uses: int = 5, today: datetime | None = None,
                 require_second_latest_comparison: bool = True, security_advisory_override: bool = True):
        self._require_second_latest = require_second_latest_comparison
        self._security_override = security_advisory_override
        self._gateway = gateway
        self._model = model
        self._min_latest_age_days = min_latest_age_days
        self._max_search_uses = max_search_uses
        self._today = today

    def recommend(self, dependency_name: str, current_version: str | None, finding: Finding) -> VersionRecommendation:
        if not self._gateway.supports_web_search:
            return VersionRecommendation(chosen="unverified", rationale="this model provider has no web search", evidence_ids=[])
        response = self._gateway.complete_structured(
            model=self._model,
            system=_SYSTEM_PROMPT,
            user=self._build_prompt(dependency_name, current_version, finding),
            json_schema=_SCHEMA,
            enable_web_search=True,
            max_search_uses=self._max_search_uses,
        )
        evidence = self._to_evidence(response.get("evidence", []))
        return self._decide(response, evidence)

    def _build_prompt(self, dependency_name: str, current_version: str | None, finding: Finding) -> str:
        return (
            f"Dependency: {dependency_name}\n"
            f"Currently pinned version: {current_version or '(unknown)'}\n"
            f"Finding that raised this: {finding.detail}\n\n"
            "Research this dependency's latest and second-latest stable releases and call "
            "record_result."
        )

    def _to_evidence(self, raw_list: list) -> list[Evidence]:
        retrieved_at = (self._today or datetime.now(timezone.utc)).isoformat()
        return [
            Evidence(
                url=raw["url"],
                retrieved_at=retrieved_at,
                claim=raw["claim"],
                source_tier=str(raw.get("source_tier", "blogs")),
                confidence=str(raw.get("confidence", "")),
                source_published_at=raw.get("source_published_at"),
            )
            for raw in raw_list
            if isinstance(raw, dict) and is_web_url(raw.get("url")) and raw.get("claim")
        ]

    def _decide(self, response: dict, evidence: list[Evidence]) -> VersionRecommendation:
        """plan.md §7's 5-rule decision tree, applied in this exact
        order — each rule is checked only once the ones before it have
        been ruled out, matching the plan's own "in this order" framing
        (not independently-scored heuristics)."""
        evidence_ids = list(range(len(evidence)))
        advisory = response.get("security_advisory")
        latest_version = response.get("latest_version")
        second_latest_version = response.get("second_latest_version")
        latest_age_days = response.get("latest_age_days")
        latest_issues = [i for i in response.get("latest_known_issues", []) if isinstance(i, dict)]

        # Rule 1: a critical/high advisory affecting current..second-latest, fixed only in latest,
        # backed by advisory-grade evidence (never a blog).
        if (
            self._security_override
            and advisory
            and advisory.get("severity") in _HIGH_SEVERITY
            and advisory.get("affects_up_to_second_latest")
            and advisory.get("fixed_only_in_latest")
            and advisory.get("source_tier") in _ADVISORY_GRADE_TIERS
        ):
            return VersionRecommendation(
                chosen="latest",
                rationale=f"security advisory ({advisory.get('severity')}): {advisory.get('detail', '')} — fixed only in latest",
                evidence_ids=evidence_ids,
                risk_level_elevated=True,
            )

        # Rule 2: latest has an open critical/high issue affecting functionality.
        high_severity_latest_issues = [i for i in latest_issues if i.get("severity") in _HIGH_SEVERITY]
        if high_severity_latest_issues and second_latest_version:
            detail = "; ".join(i.get("detail", "") for i in high_severity_latest_issues)
            return VersionRecommendation(
                chosen="second_latest", rationale=f"latest has a known issue: {detail}", evidence_ids=evidence_ids
            )

        # Rule 3: latest is too young, nothing above forced urgency.
        if latest_age_days is not None and latest_age_days < self._min_latest_age_days and second_latest_version:
            return VersionRecommendation(
                chosen="second_latest",
                rationale=f"latest is only {latest_age_days} days old (< {self._min_latest_age_days}) — insufficient maturity",
                evidence_ids=evidence_ids,
            )

        # Rule 4: latest has no known blocking issue and clears the age bar.
        compared = bool(second_latest_version) or not self._require_second_latest
        if latest_version and compared and (latest_age_days is None or latest_age_days >= self._min_latest_age_days):
            return VersionRecommendation(chosen="latest", rationale="no known blocking issue; clears the maturity bar", evidence_ids=evidence_ids)

        # Rule 5: evidence for either candidate is insufficient — never a coin-flip default.
        return VersionRecommendation(chosen="unverified", rationale="insufficient evidence for either candidate version", evidence_ids=[])
