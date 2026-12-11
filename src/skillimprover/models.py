"""Shared domain model for Skill Improver (plan.md §4, §5).

Not part of plan.md §11's literal file list — added here because every
adapter and every P1 pipeline stage needs the *same* SkillModel/Finding/
MemoryContext shapes, and duplicating those dataclasses per-module would
violate DRY. One small, dependency-free module beats that duplication.

Only what P1 (stages 1-3, SKILL.md format) actually uses is implemented;
fields plan.md's schema reserves for later phases (e.g. `tests`) are kept
as empty, typed containers so later phases extend this file rather than
reshape it.
"""

from __future__ import annotations


from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any


class IngestStatus(Enum):
    """plan.md §5 stage 1's failure mode: malformed frontmatter never
    raises — it flags UNVERIFIED and the skill still loads with blanks."""

    OK = "ok"
    UNVERIFIED = "unverified"


@dataclass(frozen=True)
class SourceInfo:
    """plan.md §4 SkillModel schema's `source` block."""

    kind: str  # local_path | git_repo | zip | pasted
    path: Path
    repo_root: Path | None = None
    markers: dict[str, str] | None = None  # prompt_embedded only
    archive_path: Path | None = None  # zip only — the original .zip; `path` is the extracted scratch copy's SKILL.md

    @property
    def file(self) -> Path:
        """The file that lives in the user's tree (what git tracks and a write changes)."""
        return self.archive_path or self.path


@dataclass(frozen=True)
class DependencyLibrary:
    name: str
    version_constraint: str | None = None
    last_verified: str | None = None


@dataclass(frozen=True)
class DependencyTechnique:
    name: str
    source_url: str | None = None
    last_verified: str | None = None


@dataclass(frozen=True)
class Dependencies:
    """plan.md §4 SkillModel schema's `dependencies` block."""

    libraries: list[DependencyLibrary] = field(default_factory=list)
    techniques: list[DependencyTechnique] = field(default_factory=list)


@dataclass(frozen=True)
class BodySection:
    """plan.md §4's `body_sections[].id` — a stable id, not a fuzzy
    heading-text match, so later stages can declare `touched_sections`."""

    id: str
    heading: str | None
    text: str
    line_range: tuple[int, int]


@dataclass(frozen=True)
class AssetRef:
    path: Path
    type: str
    size_bytes: int


@dataclass
class SkillModel:
    """plan.md §4's internal Skill Model — the one shape every format
    adapter normalizes into."""

    skill_id: str
    name: str
    format: str
    source: SourceInfo
    description: str
    triggers: list[str] = field(default_factory=list)
    tools_allowed: list[str] = field(default_factory=list)
    dependencies: Dependencies = field(default_factory=Dependencies)
    body_sections: list[BodySection] = field(default_factory=list)
    assets: list[AssetRef] = field(default_factory=list)
    tests: list["TestCase"] = field(default_factory=list)  # populated starting P3 (Test stage)
    content_hash: str = ""
    files: list[str] = field(default_factory=list)  # other files in the skill's folder, by name only
    last_verified_date: str | None = None  # populated starting P2 (Research)
    ingest_status: IngestStatus = IngestStatus.OK
    ingest_warnings: list[str] = field(default_factory=list)

    def section_ids(self) -> set[str]:
        return {section.id for section in self.body_sections}


class FindingCategory(Enum):
    """plan.md §5 stage 3's `Finding{category: drift|behavior, ...}`,
    extended (P7) with `opportunity` (stage 3H, Horizon Scan) per
    plan.md's canonical categories, and (P8) with `feedback` (stage 3F)."""

    DRIFT = "drift"
    BEHAVIOR = "behavior"
    OPPORTUNITY = "opportunity"
    FEEDBACK = "feedback"


@dataclass(frozen=True)
class Finding:
    category: FindingCategory
    detail: str
    severity: str
    sections: list[str] = field(default_factory=list)
    candidate: dict | None = None  # plan.md §5 stage 3H: {"name": ..., "claim": ...} — opportunity findings only
    occurrences: int | None = None  # plan.md §5 stage 3F — feedback findings only


class EvidenceStatus(Enum):
    """plan.md §5 stage 4's three non-error outcomes for a finding:
    real evidence was found, a search found nothing (`no_evidence` —
    the finding is kept, never dropped), or the finding never needed an
    external citation in the first place (`self_evident`, `behavior`
    findings only)."""

    RESEARCHED = "researched"
    NO_EVIDENCE = "no_evidence"
    SELF_EVIDENT = "self_evident"


@dataclass(frozen=True)
class Evidence:
    """plan.md §5 stage 4's `Evidence{url, retrieved_at,
    source_published_at, claim, source_tier, confidence}`. `source_tier`
    is self-reported by the model and then policed by ResearchStage
    against `research.trusted_domains` for a named, pinned subject —
    see pipeline/research.py."""

    url: str
    retrieved_at: str
    claim: str
    source_tier: str
    confidence: str
    source_published_at: str | None = None  # None = not discoverable; always present, never silently omitted


class KnowledgeConfidence(Enum):
    """plan.md §7's Shared Knowledge Repository entry confidence —
    `verified` requires >= `knowledge_repository.min_corroborating_sources`
    independent sources; `provisional` is below that bar and always
    revalidates on a second skill's reuse, never a pure pass-through."""

    VERIFIED = "verified"
    PROVISIONAL = "provisional"


@dataclass(frozen=True)
class KnowledgeEntry:
    """plan.md §7's Shared Knowledge Repository schema — cross-skill,
    keyed by `subject_key` (`"lib:<name>"` or `"topic:<domain>"`), never
    by `skill_id`. A cache in front of Research's `web_search` call,
    never a replacement for the per-change audit log, which still
    carries the authoritative `Evidence` on every finding regardless of
    whether it came from a fresh search or a repository hit."""

    subject_key: str
    claim: str
    evidence: list[Evidence]
    confidence: KnowledgeConfidence
    first_verified_at: str
    last_verified_at: str
    ttl_expires_at: str
    verified_by_skills: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class VersionRecommendation:
    """plan.md §5 stage 4V's `VersionRecommendation{chosen, rationale,
    evidence_ids}` — the deterministic 5-rule decision tree's output
    (plan.md §7), applied in code against what `VersionIntelligenceStage`
    actually finds, never decided by the model directly."""

    chosen: str  # "latest" | "second_latest" | "current" | "unverified"
    rationale: str
    evidence_ids: list[int] = field(default_factory=list)
    risk_level_elevated: bool = False  # rule 1 (plan.md §7): a security-driven upgrade accepts a stability tradeoff openly


@dataclass(frozen=True)
class ResearchResult:
    """One of these per `Finding` fed into Research — never fewer,
    never more: plan.md §5 stage 4 requires a finding to stay present
    (as `no_evidence`) rather than be dropped when nothing is found."""

    finding: Finding
    status: EvidenceStatus
    evidence: list[Evidence] = field(default_factory=list)
    knowledge_reused: bool = False  # plan.md §7: a Shared Knowledge Repository cache hit, not a fresh web_search
    version_recommendation: VersionRecommendation | None = None  # set only for dependency-version findings (stage 4V)


class RiskLevel(Enum):
    """plan.md §11's `evidence_tier_floor_by_risk`/`quality_guards` keys —
    the 4-value risk taxonomy. Self-reported by the writer in P3; the
    *deterministic, non-LLM floor* plan.md §5 stage 7 describes is an
    Approval-stage concern (P4, not yet built) and is deliberately not
    applied here — Propose's own risk_level is advisory until Approval
    exists to floor it."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    STRUCTURAL = "structural"


class ChangeType(Enum):
    """plan.md §6's canonical `change_type` enum."""

    DEPENDENCY_VERSION = "dependency_version"
    TECHNIQUE_UPDATE = "technique_update"
    DESCRIPTION = "description"
    TRIGGER = "trigger"
    DELETION = "deletion"
    STRUCTURAL = "structural"
    PIPELINE_SELF_EDIT = "pipeline_self_edit"
    ADD_MARKERS = "add_markers"
    FEEDBACK_DERIVED = "feedback_derived"
    SECURITY_FIX = "security_fix"


@dataclass(frozen=True)
class ProposedDiff:
    """plan.md §5 stage 5's `ProposedDiff{hunk, touched_sections, reason,
    evidence_ids, risk_level, change_type}`. `evidence_ids` are indices
    into the `ResearchResult.evidence` list this diff was proposed from —
    nothing persists yet (no log until P4), so a per-call index is the
    only identity evidence needs right now."""

    finding: Finding
    hunk: str
    touched_sections: list[str]
    reason: str
    evidence_ids: list[int]
    risk_level: RiskLevel
    change_type: ChangeType
    new_text_by_section: dict[str, str]
    unsupported: bool = False  # no evidence linked (plan.md §5 stage 5) — never auto-appliable once Approval exists
    touched_sections_valid: bool = True  # the hunk's actual changed lines stayed within touched_sections ± slack
    exceeds_size_guard: bool = False  # hunk line count exceeds the ceiling for its change_type
    repeat_of: str | None = None  # plan.md §5 stage 5: set when this shape of change was rejected before
    risk_flags: tuple = ()  # new links, shell pipes and the like, for the approver
    sources: tuple = ()  # (url, what the model says it says) for each piece of evidence cited
    version_only: bool = False  # nothing but version numbers or dates differs
    source_check: str | None = None  # confirmed | missing | unreadable; None = not checked
    new_description: str | None = None  # the frontmatter description, if the edit changes it

    def apply_to(self, skill: "SkillModel") -> "SkillModel":
        """A scratch, in-memory copy of `skill` with `new_text_by_section`
        substituted in — plan.md §5 stage 6's "ProposedDiff applied in a
        scratch copy." Never writes anything; Apply (P4) is the only
        stage allowed to touch a real file. `content_hash` is left as
        the original's — nothing in P1-P3 recomputes or trusts a hash for
        this in-memory copy, since no CAS check exists before Apply."""
        new_sections = [
            BodySection(
                id=section.id,
                heading=section.heading,
                text=self.new_text_by_section.get(section.id, section.text),
                line_range=section.line_range,
            )
            for section in skill.body_sections
        ]
        return SkillModel(
            skill_id=skill.skill_id,
            name=skill.name,
            format=skill.format,
            source=skill.source,
            description=self.new_description if self.new_description is not None else skill.description,
            triggers=skill.triggers,
            tools_allowed=skill.tools_allowed,
            dependencies=skill.dependencies,
            body_sections=new_sections,
            assets=skill.assets,
            tests=skill.tests,
            content_hash=skill.content_hash,
            last_verified_date=skill.last_verified_date,
            ingest_status=skill.ingest_status,
            ingest_warnings=skill.ingest_warnings,
        )

    def shape(self) -> str:
        """A simple, stable signature for "the same kind of change" —
        plan.md §5 Memory detail's "hunk shape." Used to match a diff
        against `rejected_patterns`/`approved_patterns` (cli.py) and,
        in `pull_request` mode (P6), to recognize an already-open PR for
        what is functionally the same proposed change across separate
        CLI invocations, since Propose/Test re-running on a later
        invocation is not guaranteed to produce byte-identical output
        for "the same" underlying finding."""
        base = f"{','.join(sorted(self.touched_sections))}:{self.change_type.value}"
        # One marker, not a hash of the wording: a later run words it differently, and
        # two open pull requests for one line would conflict.
        return base if self.new_description is None else f"{base}:frontmatter"


@dataclass(frozen=True)
class TestCase:
    """plan.md §4's `SkillModel.tests[]` entries."""

    __test__ = False  # tells pytest's "Test*" collection heuristic this isn't a test class — it's a data record

    id: str
    input: str
    covers_section: str | None = None
    confirmed_by_user: bool = False


@dataclass(frozen=True)
class TestResult:
    """plan.md §5 stage 6's `TestResult{old_score, new_score, judge_notes,
    held_out_pass, coverage_of_touched_sections}`."""

    __test__ = False  # tells pytest's "Test*" collection heuristic this isn't a test class — it's a data record

    old_score: float
    new_score: float
    judge_notes: str
    held_out_pass: bool | None  # None = fewer than min_tests_for_held_out existed to check
    coverage_of_touched_sections: float
    status: str = "ok"  # "error" mirrors plan.md's "TestResult.status = error" harness-failure outcome
    samples: tuple = ()  # (task, old output, new output) — shown side by side when scores are advisory
    advisory_only: bool = False  # plan.md §8: subjective skill or feedback finding
    tests_run: int = 0
    wins: int = 0  # tasks the new text did better on, judged in both orders
    losses: int = 0
    ties: int = 0
    verdict: str = "not shown"  # better | worse | not shown
    regression_vs_history: bool = False  # worse than the best score this skill has had
    tests_confirmed: bool = False  # a person confirmed the tests these scores came from


@dataclass(frozen=True)
class RejectedPattern:
    """plan.md §5 Memory-stage-detail's `rejected_patterns`: hunk shape +
    reason for a rejected change, so stage 3/5 don't re-propose the same
    fix without new justification. `hunk_shape` is a simple, stable
    signature — `touched_sections` (sorted) + `change_type` — not a full
    diff; it only needs to be specific enough for the model to recognize
    "this is the same kind of fix," which stage 3's own prompt already
    asks it to do (plan.md §5 stage 3's "skip anything matching a prior
    rejection")."""

    skill_id: str
    hunk_shape: str
    reason: str
    rejected_at: str

    def __str__(self) -> str:
        return f"[{self.rejected_at}] rejected {self.hunk_shape}: {self.reason}"


@dataclass(frozen=True)
class ApprovedPattern:
    """plan.md §5 Memory-stage-detail's `approved_patterns`: positive
    examples for the propose prompt. `retracted` is set (via a new
    append-only record, never an edit) if the change was later rolled
    back — plan.md §5: "a pattern real-world use later proved bad would
    keep being recommended... [without this]."""

    skill_id: str
    hunk_shape: str
    reason: str
    approved_at: str
    retracted: bool = False

    def __str__(self) -> str:
        status = " (RETRACTED — do not repeat)" if self.retracted else ""
        return f"[{self.approved_at}] approved {self.hunk_shape}: {self.reason}{status}"


@dataclass
class MemoryContext:
    """plan.md §5 Memory-stage-in-detail. Always empty in P1-P3 —
    nothing before P4 (Apply/Log) ever writes an entry for any of these
    fields. `recurring_false_positives`/`prior_test_baselines`/
    `user_notes` remain empty containers in P4 too — a documented scope
    boundary, see the implementation report."""

    rejected_patterns: list[RejectedPattern] = field(default_factory=list)
    approved_patterns: list[ApprovedPattern] = field(default_factory=list)
    recurring_false_positives: list[Any] = field(default_factory=list)
    prior_test_baselines: list[Any] = field(default_factory=list)
    user_notes: list[Any] = field(default_factory=list)
    memory_unavailable: bool = False

    @classmethod
    def empty(cls, *, memory_unavailable: bool = False) -> "MemoryContext":
        return cls(memory_unavailable=memory_unavailable)


@dataclass(frozen=True)
class ApprovalDecision:
    """plan.md §5 stage 7's `ApprovalDecision`."""

    approved: bool
    actor: str  # auto-derived (git user.email, falling back to the OS user) — never hand-typed (plan.md §6)
    at: str
    risk_level: RiskLevel
    reason: str | None = None
    request_changes: bool = False  # plan.md §6: awaiting_approval -> proposed, `reason` is the feedback


class DeliveryTarget(Enum):
    """plan.md §9's 6 delivery targets."""

    DOWNLOAD = "download"
    CLAUDE_CODE_GLOBAL = "claude_code_global"
    CLAUDE_CODE_PROJECT = "claude_code_project"
    CLAUDE_AI = "claude_ai"
    CLAUDE_API = "claude_api"
    PLAIN_TEXT = "plain_text"


class DeliveryStatus(Enum):
    DELIVERED = "delivered"
    DELIVERY_FAILED = "delivery_failed"
    MANUAL_ACTION_REQUIRED = "manual_action_required"  # plan.md §9: claude.ai, "say this plainly" — never reported as success
    ROLLED_BACK = "rolled_back"
    ROLLBACK_UNSUPPORTED = "rollback_unsupported"  # the target adapter marks rollback unsupported (plan.md §9)


@dataclass(frozen=True)
class DeliveryResult:
    """plan.md §5 stage 9's `DeliveryResult{target, status,
    installed_path_or_url}`."""

    target: DeliveryTarget
    status: DeliveryStatus
    installed_path_or_url: str | None = None
    message: str | None = None
    skill_api_id: str | None = None  # Claude API only — what installs.json needs to redeliver as an update
    skill_version_id: str | None = None  # Claude API only — set when this delivery was an update, not a first create


@dataclass(frozen=True)
class InstallRecord:
    """plan.md §9's `installs.json` entry: `{"version":
    ..., "delivered_at": ...}`, plus `skill_api_id` for the one target
    that needs a persistent id to update rather than recreate.
    `skill_version_id` (F13) is set only when this delivery was an
    *update* via `skills.versions.create` — None means it was the
    original `skills.create`, which is what tells rollback whether to
    delete just the latest version or the whole skill object."""

    target: DeliveryTarget
    version: str
    delivered_at: str
    skill_api_id: str | None = None
    skill_version_id: str | None = None
    source: str | None = None  # the file it came from: two skills may share a name
    file_hash: str | None = None  # local targets: what was written, to notice a hand edit


class PullRequestState(Enum):
    """plan.md §6's `pull_request` mode: a PR is open (awaiting a human
    merge decision), merged (the merge event *is* the `approved`
    transition, `actor` = merger), or closed without merging (treated
    like an ordinary rejection)."""

    OPEN = "open"
    MERGED = "merged"
    CLOSED_UNMERGED = "closed_unmerged"


@dataclass(frozen=True)
class PullRequestInfo:
    """Everything the PR-is-the-approval-UI flow needs to persist across
    separate CLI invocations (plan.md §6: "a stateless-between-
    invocations CLI... has nowhere else to learn 'was this approved'
    from... except the persisted record") — logged on the
    `awaiting_approval` entry and re-derived from the log on every later
    `apply` run, never trusted from in-process state alone."""

    branch_name: str
    base_branch: str
    number: str | None = None
    url: str | None = None
    state: PullRequestState = PullRequestState.OPEN
    merged_by: str | None = None
    merged_at: str | None = None
    head_sha: str | None = None  # the last commit on the PR's branch
    merge_sha: str | None = None  # the commit the merge made on the base branch


@dataclass(frozen=True)
class BranchProtectionResult:
    """plan.md §6: checked *on every run* that uses `pull_request` mode
    (branch protection is a repo setting a later admin action can
    remove) — "a required reviewer is enforced and self-merge is
    disallowed." `ok=False` refuses that run's merge-as-approval without
    permanently disabling the mode."""

    ok: bool
    reason: str | None = None
