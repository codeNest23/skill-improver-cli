"""Entry point for the `skillimp` command (plan.md §11, §12 P1)."""

from __future__ import annotations

import argparse
import dataclasses
import fnmatch
import json
import os
import signal
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from skillimprover import __version__ as _TOOL_VERSION
from skillimprover.adapters import FormatAdapter
from skillimprover.apply_runner import ApplyRunner, ChangeOutcome
from skillimprover.adapters.dispatch import FormatDispatcher
from skillimprover.adapters.embedded import EmbeddedAdapter
from skillimprover.adapters.github import GithubAdapter
from skillimprover.adapters.prompt_file import PromptFileAdapter
from skillimprover.adapters.skill_md import SkillMdAdapter
from skillimprover.adapters.zip import ZipAdapter
from skillimprover.budget import BudgetExceededError, BudgetTrackingGateway, RunBudget
from skillimprover.config import Config, ConfigLoader
from skillimprover.delivery import Deliverer
from skillimprover import git_utils, sources
from skillimprover.gateway import AnthropicGateway, GatewayError, ModelGateway
from skillimprover.locks import LockWaitTimeout, SkillLockManager
from skillimprover.models import (
    EvidenceStatus, Finding, FindingCategory, MemoryContext, ProposedDiff, ResearchResult, SkillModel, TestResult,
)
from skillimprover.pipeline.apply import ApplyOutcome, ApplyStage
from skillimprover.pipeline.approval import ApprovalStage, CliApprovalPrompter
from skillimprover.pipeline.audit import AuditStage
from skillimprover.pipeline.deliver import InstallsTracker
from skillimprover.pipeline.policy import PolicyEngine, drift
from skillimprover.pipeline.project_ingest import ProjectIngest
from skillimprover.pipeline.horizon_scan import HorizonScanStage
from skillimprover.pipeline.guards import path_matches
from skillimprover.pipeline.ingest import IngestStage, NoAdapterError
from skillimprover.pipeline.journal import ChangeJournal, ChangelogWriter
from skillimprover.pipeline.knowledge import KnowledgeRepository
from skillimprover.pipeline.log import AuditLog
from skillimprover.pipeline.memory import MemoryStage
from skillimprover.pipeline.propose import ProposeStage
from skillimprover.pipeline.pull_request import GhPullRequestGateway, PullRequestFlow, PullRequestTracker
from skillimprover.pipeline.release_watch import PyPiReleaseChecker, ReleaseWatchStage, ReleaseWatermarkStore
from skillimprover.pipeline.research import ResearchStage
from skillimprover.pipeline.skills_api import SkillsApiHarness, pending_uploads
from skillimprover.pipeline.test import TestStage
from skillimprover.pipeline.version_intelligence import VersionIntelligenceStage
from skillimprover.providers import (
    PROVIDERS, ClaudeCodeGateway, OllamaGateway, OpenAICompatibleGateway, ProviderConfigError, resolve_endpoint,
)
from skillimprover.terminal import printable
from skillimprover.signing import SigningKeyStore
from skillimprover.state_machine import ChangeState, FailureReason


_FAILED_STATES = {ChangeState.FAILED.value, ChangeState.ROLLBACK_FAILED.value, ChangeState.ROLLED_BACK.value}
# A change that needs nothing more: it is live, or a person said no.
DONE_STATES = {ChangeState.DELIVERED.value, ChangeState.POST_APPLY_CHECK.value, ChangeState.REJECTED.value}


class DiscoveryService:
    """File discovery (plan.md §4) — unrelated to Horizon Scan (§3's
    naming note). Described in the plan as CLI-layer behavior ("CLI
    prompt lets the user toggle each row"); P1 implements the scan +
    include/exclude filtering non-interactively and defers the
    interactive confirmation table to a later pass, since it's UX
    polish, not part of P1's acceptance criterion."""

    def __init__(
        self, project_root: Path, *, scan_paths: list[str], include: list[str], exclude: list[str],
        hidden: list[str] | None = None,
    ):
        self._hidden = hidden or []
        self._project_root = project_root
        self._scan_paths = scan_paths
        self._include = include
        self._exclude = exclude

    def discover(self) -> list[Path]:
        """Skill folders, marker-block files, and any file named outright."""
        found: dict[Path, None] = {}  # dict for order-preserving de-dup
        for scan_path in self._scan_paths:
            root = self._resolve(scan_path)
            if root.is_file():
                found[(root.parent if root.name == "SKILL.md" else root).resolve()] = None
                continue
            if not root.is_dir():
                continue
            for skill_md in sorted(root.rglob("SKILL.md")):
                if ".skillimprover" not in skill_md.relative_to(root).parts:
                    found[skill_md.parent.resolve()] = None
            for name in ("CLAUDE.md", "AGENTS.md"):
                for marked in sorted(root.rglob(name)):
                    if ".skillimprover" not in marked.relative_to(root).parts and EmbeddedAdapter().can_handle(marked):
                        found[marked.resolve()] = None
        return [path for path in found if self._is_selected(path)]

    def _resolve(self, scan_path: str) -> Path:
        expanded = Path(scan_path).expanduser()
        return expanded if expanded.is_absolute() else (self._project_root / expanded)

    def _is_selected(self, path: Path) -> bool:
        if path_matches(path, self._hidden, self._project_root):
            return False  # security.exclude_paths: not even listed
        try:
            relative = str(path.relative_to(self._project_root))
        except ValueError:
            relative = str(path)
        if any(fnmatch.fnmatch(relative, pattern) for pattern in self._exclude):
            return False
        if self._include:
            return any(fnmatch.fnmatch(relative, pattern) for pattern in self._include)
        return True


@dataclass
class ProposeTestOutcome:
    """One finding's best Propose->Test result after up to
    `quality_guards.max_propose_test_iterations` rounds. Kept here, not
    in models.py — this is the orchestration loop's own result shape,
    not one of plan.md's per-stage data schemas (plan.md §8: exhausting
    the cap always resolves to `unresolved`, never silently re-queued)."""

    diff: ProposedDiff
    test_result: TestResult
    iterations: int
    status: str  # "resolved" | "unresolved"
    held_out_tests: list = field(default_factory=list)  # for Apply's 8.5 re-run (plan.md §5 stage 8.5)


@dataclass
class SkillAuditResult:
    """Per-skill outcome: findings, their research evidence, proposed
    diffs with test results, or why there isn't any yet. Kept here
    rather than in models.py — this is the CLI/orchestration layer's own
    result shape, not one of plan.md's data schemas."""

    path: Path
    skill: SkillModel | None = None
    memory: MemoryContext | None = None
    findings: list[Finding] = field(default_factory=list)
    research_results: list[ResearchResult] = field(default_factory=list)
    proposals: list[ProposeTestOutcome | None] = field(default_factory=list)  # 1:1 with findings; None where propose/test errored
    error: str | None = None  # ingest/audit failed — nothing usable for this skill
    suppressed: list[str] = field(default_factory=list)  # findings skipped because of memory
    no_edit: list[str] = field(default_factory=list)  # findings with no proposal, so none is dropped silently
    research_error: str | None = None  # findings exist, but Research (stage 4) couldn't run
    propose_test_error: str | None = None  # findings/evidence exist, but Propose/Test (stages 5-6) couldn't run


class ProposeTestLoop:
    """Orchestrates Propose -> Test for one finding, retrying up to
    `quality_guards.max_propose_test_iterations` times and feeding the
    prior judge_notes/score back into the next Propose attempt (plan.md
    §8). Kept here, not inside ProposeStage or TestStage — neither one
    alone should own "run my sibling stage and loop" (single
    responsibility); this mirrors where SkillAuditRunner already lives
    for the same reason.

    Tests are generated once per finding, on the first iteration, and
    reused across retries — regenerating them every iteration would let
    the held-out split silently change out from under a "refinement,"
    defeating the point of holding anything out at all."""

    def __init__(self, propose: ProposeStage, test: TestStage, *, max_iterations: int, subjective=None):
        self._is_subjective = subjective or (lambda _skill: False)
        self._propose = propose
        self._test = test
        self._max_iterations = max_iterations

    def run(
        self, skill: SkillModel, finding: Finding, research: ResearchResult, memory: MemoryContext,
        prior_feedback: str | None = None,
    ) -> ProposeTestOutcome | None:
        visible_tests, held_out_tests = self._test.split_held_out(skill.tests) if skill.tests else ([], [])
        best: tuple[ProposedDiff, TestResult] | None = None

        for iteration in range(1, self._max_iterations + 1):
            diff = self._propose.propose(
                skill, finding, research.evidence, memory=memory, visible_tests=visible_tests, prior_feedback=prior_feedback,
                version_recommendation=research.version_recommendation,
            )
            if not diff.hunk:  # the writer changed nothing: there is nothing to test or approve
                prior_feedback = f"{prior_feedback or ''} The last attempt left the text unchanged.".strip()
                continue
            if (not visible_tests and not held_out_tests) and not skill.tests:
                generated = self._test.generate_tests(skill)
                visible_tests, held_out_tests = self._test.split_held_out(generated)

            result = self._test.run(skill, diff, visible_tests, held_out_tests)
            best_ever = max(memory.prior_test_baselines, default=None)
            result = dataclasses.replace(
                result,
                advisory_only=finding.category is FindingCategory.FEEDBACK or self._is_subjective(skill),
                regression_vs_history=bool(result.tests_run) and best_ever is not None and result.new_score < best_ever,
            )
            if best is None or result.new_score > best[1].new_score:
                best = (diff, result)
            if result.status == "ok" and result.new_score >= result.old_score and result.held_out_pass is not False:
                return ProposeTestOutcome(diff=diff, test_result=result, iterations=iteration, status="resolved", held_out_tests=held_out_tests)
            prior_feedback = f"Iteration {iteration} scored new={result.new_score:.2f} vs old={result.old_score:.2f}: {result.judge_notes}"

        if best is None:
            return None
        return ProposeTestOutcome(diff=best[0], test_result=best[1], iterations=self._max_iterations, status="unresolved", held_out_tests=held_out_tests)


class SkillAuditRunner:
    """Wires Ingest -> Memory -> Audit -> Research -> Propose/Test
    (stages 1-6) for each discovered path. One bad skill never aborts
    the run — plan.md §10's "a transient failure processing one
    skill/finding is not a reason to abort the whole run" applies just
    as well to a single malformed skill, or to any one stage failing
    after an earlier one already succeeded. Still entirely report-only:
    nothing here, or in anything it calls, ever writes to a skill file
    or `.skillimprover/` — `autonomy.mode` is never even read (plan.md
    §12 P3: Apply doesn't exist yet to refuse, so there is structurally
    no write path for a tampered config to redirect).

    `BudgetExceededError` (P6) is handled differently from an ordinary
    `GatewayError`: it's run-level, not skill-level — once
    `budgets.max_tokens_per_run`/`max_searches_per_run` is exhausted, it
    stays exhausted for the rest of this run, so every *remaining* path
    is reported as skipped rather than each one separately re-raising
    the same already-known exhaustion (plan.md §7: "nothing is left
    half-applied")."""

    def __init__(
        self,
        ingest: IngestStage,
        memory: MemoryStage,
        audit: AuditStage,
        research: ResearchStage,
        propose_test: ProposeTestLoop,
        *,
        locks: SkillLockManager | None = None,
        eligible=None,
    ):
        self._ingest = ingest
        self._memory = memory
        self._audit = audit
        self._research = research
        self._propose_test = propose_test
        self._locks = locks
        self._eligible = eligible  # (finding, research) -> bool; False means "never propose this one"
        self.budget_exhausted = False

    def run(self, paths: list[Path]) -> list[SkillAuditResult]:
        results = []
        for path in paths:
            if self.budget_exhausted:
                results.append(SkillAuditResult(path=path, error="skipped: run budget (budgets.max_tokens_per_run/max_searches_per_run) already exhausted this run"))
                continue
            results.append(self._run_one(path))
        return results

    @contextmanager
    def locked(self, path: Path):
        """Holds the per-skill lock (plan.md §6) for `path`. An unreadable
        path takes no lock; `run` reports its ingest failure."""
        skill_id = None
        if self._locks is not None:
            try:
                skill_id = self._ingest.ingest(path).skill_id
            except (NoAdapterError, OSError):
                pass
        if skill_id is None:
            yield
            return
        with self._locks.hold(skill_id):
            yield

    def _run_one(self, path: Path) -> SkillAuditResult:
        try:
            with self.locked(path):
                return self._run_locked(path)
        except LockWaitTimeout as exc:
            return SkillAuditResult(path=path, error=str(exc))

    def ingest(self, path: Path) -> SkillModel:
        return self._ingest.ingest(path)

    def run_skill(self, skill: SkillModel) -> SkillAuditResult:
        """Stages 2-6 for a skill that has no file, such as pasted text."""
        return self._evaluate(skill, skill.source.path)

    def _run_locked(self, path: Path) -> SkillAuditResult:
        # Ingest happens under the lock, so it sees what the previous holder left behind.
        try:
            skill = self._ingest.ingest(path)
        except (NoAdapterError, OSError) as exc:
            return SkillAuditResult(path=path, error=f"ingest failed: {exc}")
        return self._evaluate(skill, path)

    def _evaluate(self, skill: SkillModel, path: Path) -> SkillAuditResult:
        memory = self._memory.load(skill.skill_id)

        try:
            findings = self._audit.audit(skill, memory)
        except BudgetExceededError as exc:
            self.budget_exhausted = True
            return SkillAuditResult(path=path, skill=skill, memory=memory, error=f"budget exceeded: {exc}")
        except GatewayError as exc:
            return SkillAuditResult(path=path, skill=skill, memory=memory, error=f"audit failed: {exc}")

        result = SkillAuditResult(
            path=path, skill=skill, memory=memory, findings=findings,
            suppressed=list(getattr(self._audit, "last_suppressed", [])),
        )
        try:
            result.research_results, result.research_error = self._research_each(skill, findings)
            if findings and not result.research_results:
                return result
            result.proposals, result.propose_test_error = self._propose_each(skill, memory, findings, result.research_results)
            result.no_edit = [f.detail for f, p in zip(findings, result.proposals) if p is None]
        except BudgetExceededError as exc:
            self.budget_exhausted = True
            stage = "propose_test_error" if result.research_results else "research_error"
            setattr(result, stage, f"budget exceeded: {exc}")
        return result

    def _research_each(self, skill: SkillModel, findings: list[Finding]):
        """One finding failing doesn't take its siblings with it. If every
        one fails there is nothing to report but the error."""
        results, errors = [], []
        for finding in findings:
            try:
                results.extend(self._research.research(skill, [finding]))
            except GatewayError as exc:
                errors.append(str(exc))
                results.append(ResearchResult(finding=finding, status=EvidenceStatus.NO_EVIDENCE))
        if errors and len(errors) == len(findings):
            return [], f"research failed: {errors[0]}"
        return results, f"research failed for {len(errors)} finding(s): {errors[0]}" if errors else None

    def _propose_each(self, skill: SkillModel, memory: MemoryContext, findings, research_results):
        proposals, errors = [], []
        for finding, research in zip(findings, research_results):
            if self._eligible is not None and not self._eligible(finding, research):
                proposals.append(None)
                continue
            try:
                proposals.append(self._propose_test.run(skill, finding, research, memory))
            except GatewayError as exc:
                errors.append(str(exc))
                proposals.append(None)
        return proposals, f"propose/test failed: {errors[0]}" if errors else None

    def repropose(self, result: SkillAuditResult, research: ResearchResult, feedback: str) -> ProposeTestOutcome:
        return self._propose_test.run(result.skill, research.finding, research, result.memory, prior_feedback=feedback)


class TextReportFormatter:
    """Presentation only — separate from SkillAuditRunner so "how the
    pipeline runs" and "how results are displayed" can change
    independently (single responsibility)."""

    def format(self, results: list[SkillAuditResult]) -> str:
        if not results:
            return "No skills discovered."
        return printable("\n\n".join(self._format_one(result) for result in results))

    def _format_one(self, result: SkillAuditResult) -> str:
        lines = [f"== {result.path} =="]
        if result.error:
            lines.append(f"ERROR: {result.error}")
            return "\n".join(lines)

        skill = result.skill
        lines.append(f"name: {skill.name}  format: {skill.format}  status: {skill.ingest_status.value}")
        for warning in skill.ingest_warnings:
            lines.append(f"  warning: {warning}")
        if result.memory and result.memory.memory_unavailable:
            lines.append("  warning: memory index present but unreadable (memory_unavailable)")

        if not result.findings:
            lines.append("No findings.")
            return "\n".join(lines)

        for item in result.suppressed:
            lines.append(f"  suppressed (prior decision): {item}")
        if result.research_error:
            lines.append(f"  warning: {result.research_error}")
        if result.propose_test_error:
            lines.append(f"  warning: {result.propose_test_error}")

        for detail in result.no_edit:
            lines.append(f"  no edit proposed for: {detail}")

        # research_results / proposals are each produced 1:1, in order,
        # with findings (ResearchStage's and ProposeTestLoop's own
        # contracts) — zip() degrades gracefully to "nothing shown" if
        # an earlier stage's error meant a later one never ran.
        placeholder = [None] * len(result.findings)
        for finding, research, outcome in zip(
            result.findings, result.research_results or placeholder, result.proposals or placeholder
        ):
            sections = ", ".join(finding.sections) or "(no section cited)"
            lines.append(f"  [{finding.category.value}/{finding.severity}] {finding.detail} (sections: {sections})")
            lines.extend(self._format_research(research))
            lines.extend(self._format_proposal(outcome))
        return "\n".join(lines)

    def _format_research(self, research: ResearchResult | None) -> list[str]:
        if research is None:
            return []
        if not research.evidence:
            return [f"    evidence: {research.status.value}"]
        return [
            f"    evidence ({research.status.value}): [{e.source_tier}] {e.claim} — {e.url}"
            for e in research.evidence
        ]

    def _format_proposal(self, outcome: ProposeTestOutcome | None) -> list[str]:
        if outcome is None:
            return []
        diff, result = outcome.diff, outcome.test_result
        lines = [
            f"    proposed ({outcome.status}, {outcome.iterations} iteration(s)): "
            f"[{diff.risk_level.value}/{diff.change_type.value}]"
            f"{' UNSUPPORTED' if diff.unsupported else ''}"
            f"{' INVALID-SCOPE' if not diff.touched_sections_valid else ''}"
            f"{' OVERSIZED' if diff.exceeds_size_guard else ''}"
            f" — {diff.reason}",
            f"    test: old={result.old_score:.2f} new={result.new_score:.2f} "
            f"held_out_pass={result.held_out_pass} coverage={result.coverage_of_touched_sections:.2f}",
            f"    tasks: {result.wins} better, {result.losses} worse, {result.ties} same (verdict: {result.verdict})",
        ]
        lines.extend(f"    warning: this edit {flag}" for flag in diff.risk_flags)
        lines.extend(f"      {line}" for line in diff.hunk.splitlines())
        return lines

    def format_change_outcomes(self, outcomes: list[ChangeOutcome]) -> str:
        if not outcomes:
            return "No proposed changes."
        return printable("\n\n".join(self._format_change_outcome(outcome) for outcome in outcomes))

    def _format_change_outcome(self, outcome: ChangeOutcome) -> str:
        lines = [f"== {outcome.skill.name}: {outcome.diff.finding.detail} =="]
        lines.append(f"state: {outcome.state}" + (f"  (change_id={outcome.change_id})" if outcome.change_id else ""))
        if outcome.approval_reason:
            lines.append(f"rejection reason: {outcome.approval_reason}")
        if outcome.apply_outcome and outcome.apply_outcome.reason:
            lines.append(f"reason: {outcome.apply_outcome.reason.value}")
        if outcome.detail:
            lines.append(f"detail: {outcome.detail}")
        lines.extend(f"  {line}" for line in outcome.diff.hunk.splitlines())
        return "\n".join(lines)


def _zip_adapter() -> ZipAdapter:
    # Extracted outside the project, so a report-only run still writes nothing in it.
    return ZipAdapter(scratch_dir=Path(tempfile.gettempdir()) / f"skillimp-zip-{os.getuid()}")


def _default_adapters(project_root: Path | None = None) -> list[FormatAdapter]:
    """Most specific first: PromptFile takes any other file named outright."""
    adapters: list[FormatAdapter] = []
    if project_root is not None:
        clones = project_root / ".skillimprover" / "scratch" / "github"
        adapters.extend(GithubAdapter(inner, only_under=clones) for inner in (SkillMdAdapter(), EmbeddedAdapter()))
    return [*adapters, _zip_adapter(), SkillMdAdapter(), EmbeddedAdapter(), PromptFileAdapter()]


def _build_ingest(config: Config, project_root: Path) -> IngestStage:
    return ProjectIngest(
        _default_adapters(project_root), project_root, exclude_paths=config.get("security", "exclude_paths")
    )


def _build_gateway(config: Config) -> ModelGateway:
    """Wrapped in `BudgetTrackingGateway` (P6) with a *fresh* `RunBudget`
    per call — `budgets.max_tokens_per_run`/`max_searches_per_run` are
    explicitly per-run, not persisted across CLI invocations (plan.md
    §7). Every stage that calls a model (Audit, Research, Propose,
    Test — all of `_build_audit_runner`'s and `_run_apply_command`'s
    own `TestStage`) shares this one instance, so the cap is enforced
    uniformly across the whole run, not per-stage."""
    budget = RunBudget(config.budgets_max_tokens_per_run, config.budgets_max_searches_per_run)
    return BudgetTrackingGateway(_build_provider_gateway(config), budget)


def _build_provider_gateway(config: Config) -> ModelGateway:
    llm = config.raw["llm"]
    name = llm["provider"]
    provider = PROVIDERS[name]
    if name != "anthropic":  # a project file can choose it, so never choose silently
        print(f"model provider: {name}", file=sys.stderr)
    retries = {
        "max_retries": config.gateway_max_retries,
        "base_backoff_seconds": config.gateway_base_backoff_seconds,
        "max_backoff_seconds": config.gateway_max_backoff_seconds,
    }
    if provider.kind == "anthropic":
        api_key = os.environ.get(config.api_key_env)
        if not api_key:
            raise SystemExit(
                f"{config.api_key_env} is not set. Set it, or pick another provider, "
                "for example: --provider claude-code or --provider ollama"
            )
        return AnthropicGateway(api_key=api_key, **retries)

    if not all(config.raw["models"].values()):
        raise SystemExit(f"{name} has no default model: pass --model (or set llm.model)")
    try:
        if provider.kind == "claude_code":
            return ClaudeCodeGateway(timeout_seconds=llm["timeout_seconds"])
        base_url, key = resolve_endpoint(name, provider, llm["base_url"])
    except ProviderConfigError as exc:
        raise SystemExit(str(exc)) from exc
    if provider.kind == "ollama":
        return OllamaGateway(
            base_url, max_context_tokens=llm["max_context_tokens"], timeout_seconds=llm["timeout_seconds"], **retries
        )
    return OpenAICompatibleGateway(
        base_url, key, token_field=provider.token_field, timeout_seconds=llm["timeout_seconds"], **retries
    )


def _memory_db_path(project_root: Path) -> Path:
    return project_root / ".skillimprover" / "memory.sqlite"


def _build_memory(config: Config, project_root: Path) -> MemoryStage:
    return MemoryStage(
        _memory_db_path(project_root),
        rejected_ttl_days=config.get("memory", "rejected_pattern_ttl_days"),
        recurring_ttl_multiplier=config.get("memory", "recurring_ttl_multiplier"),
    )


def _knowledge_db_path(config: Config, project_root: Path) -> Path:
    """`knowledge_repository.path` may be project-relative (the
    conservative default, plan.md §16 open question #6) or an absolute/
    `~`-expanded user-global path (the one deliberate exception to this
    project's project-scoped-by-default posture, opt-in via config)."""
    raw = Path(config.knowledge_repository_path).expanduser()
    return raw if raw.is_absolute() else project_root / raw


def _build_knowledge_repository(config: Config, project_root: Path) -> KnowledgeRepository:
    return KnowledgeRepository(
        _knowledge_db_path(config, project_root),
        ttl_days=config.knowledge_repository_ttl_days,
        soft_revalidate_at_pct=config.knowledge_repository_soft_revalidate_at_pct,
        min_corroborating_sources=config.knowledge_repository_min_corroborating_sources,
    )


def _build_version_intelligence(config: Config, gateway: ModelGateway) -> VersionIntelligenceStage | None:
    if not config.version_intelligence_enabled:
        return None
    return VersionIntelligenceStage(
        gateway, model=config.writer_model, min_latest_age_days=config.version_intelligence_min_latest_age_days,
        max_search_uses=config.research_max_sources_per_finding,
        require_second_latest_comparison=config.get("version_intelligence", "require_second_latest_comparison"),
        security_advisory_override=config.get("version_intelligence", "security_advisory_override"),
    )


def _corroboration_gate(config: Config):
    """plan.md §5 stage 3H: an uncorroborated opportunity never reaches Propose."""
    minimum = config.quality_guards_min_evidence_per_opportunity_finding

    def eligible(finding: Finding, research: ResearchResult) -> bool:
        return finding.category is not FindingCategory.OPPORTUNITY or len(research.evidence) >= minimum

    return eligible


def _subjective(config: Config, project_root: Path):
    patterns = config.get("testing", "subjective_skills")
    return lambda skill: path_matches(skill.source.path, patterns, project_root)


def _build_research_stage(config: Config, gateway: ModelGateway, project_root: Path, *, with_knowledge_cache: bool) -> ResearchStage:
    """`with_knowledge_cache` is explicit, not config-driven: `audit`
    and `horizon-scan` are report-only commands whose "writes nothing
    to disk at all" contract has been a re-verified acceptance
    criterion since P1 (`test_p1_acceptance_criterion_memory_sqlite_
    is_not_created_by_a_run` et al.) — caching to `knowledge.sqlite`
    would quietly break that invariant for a real, if small, benefit.
    Only `apply` (which already creates `.skillimprover/` files as
    part of its own normal operation) wires the real cache in."""
    return ResearchStage(
        gateway,
        model=config.writer_model,
        trusted_domains=config.research_trusted_domains,
        max_search_uses=config.research_max_sources_per_finding,
        source_priority=config.get("research", "source_priority"),
        max_sources=config.research_max_sources_per_finding,
        knowledge=_build_knowledge_repository(config, project_root) if with_knowledge_cache else None,
        version_intelligence=_build_version_intelligence(config, gateway),
        reuse_evidence_tier_floor=config.quality_guards_evidence_tier_floor_low,
    )


def _build_journal(config: Config, log: AuditLog) -> ChangeJournal:
    return ChangeJournal(log, tool_version=_TOOL_VERSION)


def _build_changelog(config: Config, project_root: Path) -> ChangelogWriter:
    return ChangelogWriter(project_root / config.raw["logging"]["changelog_dir"])


def _build_deliverer(config: Config, project_root: Path, log: AuditLog) -> Deliverer:
    def api_client():
        import anthropic

        return anthropic.Anthropic(api_key=os.environ[config.api_key_env]).skills

    return Deliverer(
        project_root, _build_journal(config, log), InstallsTracker(project_root / ".skillimprover" / "installs.json", log),
        SkillMdAdapter(), config.get("delivery", "default_targets"),
        api_client=api_client if os.environ.get(config.api_key_env) else None,
        state_dir=log.state_dir,
    )


def _build_harness(config: Config, log: AuditLog, budget=None) -> SkillsApiHarness | None:
    key = os.environ.get(config.api_key_env)
    if not key:
        return None
    import anthropic

    return SkillsApiHarness(anthropic.Anthropic(api_key=key), log, model=config.writer_model, budget=budget)


def _harness_for(config: Config, gateway: ModelGateway, project_root: Path) -> SkillsApiHarness | None:
    if not config.get("testing", "skills_api_harness") or config.raw["llm"]["provider"] != "anthropic":
        return None
    return _build_harness(config, _build_audit_log(config, project_root), getattr(gateway, "budget", None))


def _sweep_leftover_uploads(args: argparse.Namespace) -> None:
    """plan.md §8: every invocation removes a test upload an earlier one left."""
    if getattr(args, "command", None) == "cleanup" or not hasattr(args, "project_root"):
        return
    project_root = Path(args.project_root).resolve()
    config = ConfigLoader().load(project_root)
    log_path = project_root / config.raw["logging"]["log_path"]
    if not log_path.is_file():
        return
    try:
        log = _build_audit_log(config, project_root)
        if pending_uploads(log.read_all()):
            harness = _build_harness(config, log)
            if harness is None:
                print("warning: a test upload was never deleted — set the API key and run `skillimp cleanup`")
            else:
                harness.sweep()
    except (OSError, ValueError) as exc:
        print(f"warning: could not check for leftover test uploads: {exc}")


def _commit_hashtail(config: Config, project_root: Path) -> None:
    """plan.md §6: once per run, so a rewritten log shows up against git history."""
    hashtail = project_root / ".skillimprover" / "log.jsonl.hashtail"
    repo = git_utils.find_repo_root(project_root)
    if config.get("logging", "commit_hashtail") and repo is not None and hashtail.is_file():
        git_utils.commit_one_file(repo, hashtail, "skillimp: record audit log hashtail")


def _build_lock_manager(config: Config, project_root: Path) -> SkillLockManager:
    return SkillLockManager(
        project_root / ".skillimprover" / "locks",
        timeout_seconds=config.concurrency_lock_wait_timeout_minutes * 60,
    )


def _build_audit_runner(
    config: Config, gateway: ModelGateway, project_root: Path, *, with_knowledge_cache: bool = False, audit=None, eligible=None, locks=None
) -> SkillAuditRunner:
    propose = ProposeStage(
        gateway,
        model=config.writer_model,
        max_diff_lines=config.quality_guards_max_diff_lines_per_change,
        max_diff_lines_structural=config.quality_guards_max_diff_lines_per_change_structural,
        section_scope_slack_lines=config.quality_guards_section_scope_slack_lines,
        page_reader=sources.read_page if config.get("research", "verify_sources") else None,
    )
    test = TestStage(
        gateway,
        test_generator_model=config.test_generator_model,
        judge_model=config.judge_model,
        task_runner_model=config.writer_model,
        held_out_ratio=config.testing_held_out_ratio,
        min_tests_for_held_out=config.testing_min_tests_for_held_out,
        harness=_harness_for(config, gateway, project_root),
    )
    return SkillAuditRunner(
        ingest=_build_ingest(config, project_root),
        memory=_build_memory(config, project_root),
        audit=audit or AuditStage(
            gateway, model=config.writer_model, max_body_lines=config.get("quality_guards", "max_skill_body_lines")
        ),
        research=_build_research_stage(config, gateway, project_root, with_knowledge_cache=with_knowledge_cache),
        propose_test=ProposeTestLoop(
            propose, test, max_iterations=config.quality_guards_max_propose_test_iterations,
            subjective=_subjective(config, project_root),
        ),
        locks=locks or _build_lock_manager(config, project_root),  # pass one in if the caller already holds a lock
        eligible=eligible or _corroboration_gate(config),
    )


class _HorizonScanAsAudit:
    """Adapts `HorizonScanStage.scan()` to `SkillAuditRunner`'s
    expected `audit.audit(skill, memory)` shape — lets `horizon-scan`
    reuse `SkillAuditRunner`'s substantial error/budget-exhaustion
    handling as-is (DRY) instead of duplicating it for what is, from
    the runner's point of view, just a different finding-producing
    call. `AuditStage` itself is untouched — this adapter lives here,
    not there, since "scan" and "audit" are deliberately different
    stages with different inputs (plan.md §5), not one renamed."""

    def __init__(self, horizon_scan: HorizonScanStage):
        self._horizon_scan = horizon_scan

    def audit(self, skill: SkillModel, memory: MemoryContext) -> list[Finding]:
        return self._horizon_scan.scan(skill, memory)


def _build_horizon_scan_runner(config: Config, gateway: ModelGateway, project_root: Path) -> SkillAuditRunner:
    propose = ProposeStage(
        gateway,
        model=config.writer_model,
        max_diff_lines=config.quality_guards_max_diff_lines_per_change,
        max_diff_lines_structural=config.quality_guards_max_diff_lines_per_change_structural,
        section_scope_slack_lines=config.quality_guards_section_scope_slack_lines,
        page_reader=sources.read_page if config.get("research", "verify_sources") else None,
    )
    test = TestStage(
        gateway,
        test_generator_model=config.test_generator_model,
        judge_model=config.judge_model,
        task_runner_model=config.writer_model,
        held_out_ratio=config.testing_held_out_ratio,
        min_tests_for_held_out=config.testing_min_tests_for_held_out,
    )
    horizon_scan = HorizonScanStage(
        gateway, model=config.writer_model, max_search_uses=config.horizon_scan_max_searches_per_skill,
        knowledge=_build_knowledge_repository(config, project_root),  # read-only use (.lookup() never creates the file) — safe for a report-only command
    )
    return SkillAuditRunner(
        ingest=_build_ingest(config, project_root),
        memory=_build_memory(config, project_root),
        audit=_HorizonScanAsAudit(horizon_scan),
        research=_build_research_stage(config, gateway, project_root, with_knowledge_cache=False),
        propose_test=ProposeTestLoop(
            propose, test, max_iterations=config.quality_guards_max_propose_test_iterations,
            subjective=_subjective(config, project_root),
        ),
        locks=_build_lock_manager(config, project_root),
    )


def _discovery_for(args: argparse.Namespace, config: Config, project_root: Path) -> DiscoveryService:
    return DiscoveryService(
        project_root,
        scan_paths=[str(p) for p in args.paths] if args.paths else config.discovery_scan_paths,
        include=[] if args.paths else config.discovery_include,  # a path you name is a path you want
        exclude=config.discovery_exclude,
        hidden=config.get("security", "exclude_paths"),
    )


def _discover(args: argparse.Namespace, config: Config, project_root: Path) -> list[Path]:
    """Discovery, minus the copies Deliver installed from a skill that is also
    in the list — auditing both would propose every change twice."""
    paths = _discovery_for(args, config, project_root).discover()
    installed_root = (project_root / ".claude" / "skills").resolve()
    installs = project_root / ".skillimprover" / "installs.json"
    if args.paths or not installs.is_file():
        return paths
    copies = {name for name, targets in json.loads(installs.read_text(encoding="utf-8")).items()
              if "claude_code_project" in targets}
    originals = {p.name for p in paths if p.resolve().parent != installed_root}
    return [p for p in paths if not (p.resolve().parent == installed_root and p.name in copies & originals)]


def _build_audit_log(config: Config, project_root: Path) -> AuditLog:
    store = SigningKeyStore()
    signing_key = store.load_or_create(project_root)
    return AuditLog(
        anchor_path=store.anchor_path(project_root),
        log_path=project_root / config.raw["logging"]["log_path"],
        hashtail_path=project_root / ".skillimprover" / "log.jsonl.hashtail",
        signing_key=signing_key,
    )


def _unchecked_applies(log: AuditLog) -> list[dict]:
    """Only while the file still holds that edit, uncommitted. Committing,
    reverting, changing or removing it is the person's answer."""
    ingest = IngestStage(_default_adapters())
    waiting = []
    for entry in log.find_unchecked_applies():
        path = Path(entry["path"]) if entry.get("path") else None
        if path is not None:
            if not path.is_file():
                continue
            repo = git_utils.find_repo_root(path)
            if repo is not None and git_utils.is_working_tree_clean(repo, path):
                continue
            try:
                if entry.get("version_after") and ingest.ingest(path).content_hash != entry["version_after"]:
                    continue
            except (NoAdapterError, OSError, ValueError):
                pass  # unreadable now: still worth a look
        waiting.append(entry)
    return waiting


def _warn_unconfirmed_applies(config: Config, project_root: Path) -> None:
    """plan.md §5 stage 10: the next run surfaces an apply that never
    confirmed. Read-only; does nothing in a project with no log."""
    if not (project_root / config.raw["logging"]["log_path"]).is_file():
        return
    try:
        log = _build_audit_log(config, project_root)
        unconfirmed, unchecked = log.find_unconfirmed_applies(), _unchecked_applies(log)
    except (OSError, ValueError) as exc:
        print(f"warning: the audit log could not be read: {exc}")
        return
    for entry in unconfirmed:
        print(f"apply_unconfirmed: change_id={entry.get('change_id')} skill={entry.get('skill')} ts={entry.get('ts')} — needs human reconciliation")
    for entry in unchecked:
        print(f"apply_unchecked: change_id={entry.get('change_id')} skill={entry.get('skill')} — never checked: review it with git diff, then commit or revert it")


def _warn_policy_drift(config: Config, project_root: Path) -> None:
    if not (project_root / config.raw["logging"]["log_path"]).is_file():
        return
    log = _build_audit_log(config, project_root)
    if any(e.get("state") == "policy_change" for e in log.read_all()):
        problem = drift(config.raw, log)
        if problem:
            print(f"warning: {problem}")


def _use_repo(args: argparse.Namespace, project_root: Path) -> None:
    if getattr(args, "repo", None):
        from skillimprover.cli_sources import clone_repo

        args.paths = [clone_repo(args.repo, project_root)]


def _run_audit_command(args: argparse.Namespace) -> int:
    project_root = Path(args.project_root).resolve()
    _use_repo(args, project_root)
    config = ConfigLoader().load(project_root)
    _warn_unconfirmed_applies(config, project_root)
    _warn_policy_drift(config, project_root)
    gateway = _build_gateway(config)
    runner = _build_audit_runner(config, gateway, project_root)

    results = runner.run(_discover(args, config, project_root))
    print(TextReportFormatter().format(results))
    return 1 if any(r.error or r.research_error or r.propose_test_error for r in results) else 0


def _run_horizon_scan_command(args: argparse.Namespace) -> int:
    """plan.md §12 P7: Horizon Scan (3H) + Research (4, now knowledge-
    repository-aware) + Propose/Test (5-6) — report-only, same shape as
    `audit`. Cadence-gating ("run this only once `horizon_scan.
    cadence_days` has elapsed") is deliberately not enforced here — see
    `pipeline/horizon_scan.py`'s own module docstring: that's Monitor's
    job, and this command is the explicit, user-invoked way around it."""
    project_root = Path(args.project_root).resolve()
    config = ConfigLoader().load(project_root)
    if not config.horizon_scan_enabled:
        print("horizon_scan.enabled is false in config — nothing to do.")
        return 0
    gateway = _build_gateway(config)
    runner = _build_horizon_scan_runner(config, gateway, project_root)

    results = runner.run(_discover(args, config, project_root))
    print(TextReportFormatter().format(results))
    return 1 if any(r.error or r.research_error or r.propose_test_error for r in results) else 0


def _build_approval_stage() -> ApprovalStage:
    return ApprovalStage(CliApprovalPrompter())


def _build_test_stage(config: Config, gateway: ModelGateway, harness=None) -> TestStage:
    return TestStage(
        gateway,
        harness=harness,
        test_generator_model=config.test_generator_model,
        judge_model=config.judge_model,
        task_runner_model=config.writer_model,
        held_out_ratio=config.testing_held_out_ratio,
        min_tests_for_held_out=config.testing_min_tests_for_held_out,
    )


def _build_pull_request_flow(config: Config, gateway: ModelGateway, project_root: Path, log: AuditLog) -> PullRequestFlow:
    return PullRequestFlow(
        GhPullRequestGateway(),
        PullRequestTracker(log),
        _build_ingest(config, project_root),
        _build_test_stage(config, gateway),
        log,
        tool_version=_TOOL_VERSION,
    )


def _build_apply_runner(config: Config, gateway: ModelGateway, project_root: Path, runner: SkillAuditRunner, mode: str) -> ApplyRunner:
    memory = _build_memory(config, project_root)
    audit_log = _build_audit_log(config, project_root)
    apply_stage = ApplyStage(
        FormatDispatcher(_zip_adapter()), _build_ingest(config, project_root), _build_test_stage(config, gateway, _harness_for(config, gateway, project_root)),
        audit_log, tool_version=_TOOL_VERSION
    )
    extras = {
        "journal": _build_journal(config, audit_log),
        "changelog": _build_changelog(config, project_root),
        "deliverer": _build_deliverer(config, project_root, audit_log),
        "smoke_test": config.get("testing", "post_apply_smoke_test"),
        "verify_log": audit_log.verify,
        "cache_dir": project_root / ".skillimprover" / "cache",
    }
    if mode == "pull_request":
        extras["pull_request_flow"] = _build_pull_request_flow(config, gateway, project_root, audit_log)
        extras["format_adapter"] = FormatDispatcher(_zip_adapter())
    if mode == "policy":
        extras["policy"] = PolicyEngine(config.raw, audit_log, can_ask=sys.stdin.isatty)
    return ApplyRunner(runner, _build_approval_stage(), apply_stage, memory, mode=mode, **extras)


def _run_apply_command(args: argparse.Namespace) -> int:
    project_root = Path(args.project_root).resolve()
    _use_repo(args, project_root)
    config = ConfigLoader().load(project_root)
    _warn_unconfirmed_applies(config, project_root)
    gateway = _build_gateway(config)
    mode = "dry_run" if args.dry_run else config.raw["autonomy"]["mode"]
    # dry_run's own contract is "report-only... never writes" (cli.py's
    # ApplyRunner docstring) — same reasoning as audit/horizon-scan's
    # knowledge-cache exclusion above; only a mode that can actually
    # write gets the cache's real write-through.
    runner = _build_audit_runner(config, gateway, project_root, with_knowledge_cache=mode != "dry_run")
    apply_runner = _build_apply_runner(config, gateway, project_root, runner, mode)

    outcomes = apply_runner.run(_discover(args, config, project_root))
    if mode != "dry_run":
        _commit_hashtail(config, project_root)
    print(TextReportFormatter().format_change_outcomes(outcomes))
    for note in apply_runner.notes:
        print(printable(note))
    for error in apply_runner.errors:
        print(printable(f"error: {error}"))
    return 1 if apply_runner.errors or any(o.state in _FAILED_STATES for o in outcomes) else 0


def _skills_depending_on(
    paths: list[Path], newly_released: list[str], ingest: IngestStage | None = None, unreadable: list | None = None
) -> list[Path]:
    """R2.9's "fires only on a new release" still has to land on the
    *right* skills — filters discovered paths down to the ones whose
    declared dependencies actually name one of the newly-released
    libraries, via a cheap, no-model-call ingest (not Audit itself)."""
    ingest = ingest or IngestStage(_default_adapters())
    released = set(newly_released)
    matched = []
    for path in paths:
        try:
            skill = ingest.ingest(path)
        except (NoAdapterError, OSError) as exc:
            if unreadable is not None and "excluded" not in str(exc):
                unreadable.append(f"{path}: {exc}")
            continue
        if {lib.name for lib in skill.dependencies.libraries} & released:
            matched.append(path)
    return matched


def _run_triggers_check_releases_command(args: argparse.Namespace) -> int:
    """R2.9 (plan.md §12 P6): the entry point the CI action's scheduled
    run calls. Cheap and model-call-free until a watched dependency has
    genuinely released something new — only then does it drive the
    real, budgeted audit+apply pipeline, scoped to the skills that
    actually declare that dependency."""
    project_root = Path(args.project_root).resolve()
    config = ConfigLoader().load(project_root)
    watched = config.triggers_watch_releases_for
    if not watched:
        print("no dependencies configured under triggers.watch_releases_for; nothing to do")
        return 0

    watermarks = ReleaseWatermarkStore(project_root / ".skillimprover" / "release_watermarks.json")
    release_watch = ReleaseWatchStage(PyPiReleaseChecker(), watermarks)
    newly_released = release_watch.check(watched, defer=True)
    if not newly_released:
        print("no new releases detected for any watched dependency")
        return 0
    print(f"newly released: {', '.join(newly_released)}")

    all_paths = _discover(args, config, project_root)
    unreadable: list[str] = []
    affected_paths = _skills_depending_on(all_paths, newly_released, _build_ingest(config, project_root), unreadable)
    for problem in unreadable:
        print(printable(f"error: {problem}"))
    if unreadable and not affected_paths:
        return 1  # it may be the one that depends on the release
    if not affected_paths:
        release_watch.commit()
        print("no discovered skill declares a dependency on any newly-released library")
        return 0

    gateway = _build_gateway(config)
    mode = config.raw["autonomy"]["mode"]
    runner = _build_audit_runner(config, gateway, project_root, with_knowledge_cache=mode != "dry_run")
    apply_runner = _build_apply_runner(config, gateway, project_root, runner, mode)

    outcomes = apply_runner.run(affected_paths)
    if mode != "dry_run":
        _commit_hashtail(config, project_root)
    print(TextReportFormatter().format_change_outcomes(outcomes))
    for note in apply_runner.notes:
        print(printable(note))
    for error in apply_runner.errors:
        print(printable(f"error: {error}"))
    if unreadable or apply_runner.errors or any(o.state in _FAILED_STATES for o in outcomes):
        return 1  # the releases stay new, so the next run tries again
    done = DONE_STATES | ({ChangeState.AWAITING_APPROVAL.value} if mode == "pull_request" else set())
    if mode != "dry_run" and all(o.state in done for o in outcomes):
        release_watch.commit()
    return 0


def _run_log_verify_command(args: argparse.Namespace) -> int:
    project_root = Path(args.project_root).resolve()
    config = ConfigLoader().load(project_root)
    audit_log = _build_audit_log(config, project_root)

    result = audit_log.verify()
    if result.ok:
        print(f"OK — {result.entry_count} entries verified, hash+MAC chain intact.")
    else:
        print(f"FAILED at entry {result.broken_at}: {result.reason}")

    unconfirmed = audit_log.find_unconfirmed_applies()
    for entry in unconfirmed:
        print(f"apply_unconfirmed: change_id={entry.get('change_id')} skill={entry.get('skill')} ts={entry.get('ts')} — needs human reconciliation")

    return 0 if result.ok else 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="skillimp")
    subparsers = parser.add_subparsers(dest="command", required=True)

    audit_parser = subparsers.add_parser(
        "audit",
        help="run Ingest/Memory/Audit/Research/Propose/Test (stages 1-6) and report findings, evidence, and proposed diffs",
    )
    audit_parser.add_argument("paths", nargs="*", type=Path, help="skill paths to audit (default: config's discovery.scan_paths)")
    audit_parser.add_argument("--project-root", default=".", help="project root (default: current directory)")
    audit_parser.add_argument("--repo", help="git URL: clone it and audit the skills inside")
    audit_parser.set_defaults(handler=_run_audit_command)

    horizon_scan_parser = subparsers.add_parser(
        "horizon-scan",
        help="run Horizon Scan (3H) + Research/Propose/Test — report-only; cadence-gating is `monitor tick`'s job, not enforced here",
    )
    horizon_scan_parser.add_argument("paths", nargs="*", type=Path, help="skill paths to scan (default: config's discovery.scan_paths)")
    horizon_scan_parser.add_argument("--project-root", default=".", help="project root (default: current directory)")
    horizon_scan_parser.set_defaults(handler=_run_horizon_scan_command)

    apply_parser = subparsers.add_parser(
        "apply",
        help="run the full pipeline (stages 1-8.5) — asks for real approval and writes real files in review mode",
    )
    apply_parser.add_argument("paths", nargs="*", type=Path, help="skill paths to apply (default: config's discovery.scan_paths)")
    apply_parser.add_argument("--project-root", default=".", help="project root (default: current directory)")
    apply_parser.add_argument("--dry-run", action="store_true", help="propose and test, but never ask approval or write anything")
    apply_parser.add_argument("--repo", help="git URL: changes are committed to a branch in a local clone")
    apply_parser.set_defaults(handler=_run_apply_command)

    log_parser = subparsers.add_parser("log", help="audit log operations")
    log_subparsers = log_parser.add_subparsers(dest="log_command", required=True)
    log_verify_parser = log_subparsers.add_parser("verify", help="verify the hash+MAC chain and list unconfirmed applies")
    log_verify_parser.add_argument("--project-root", default=".", help="project root (default: current directory)")
    log_verify_parser.set_defaults(handler=_run_log_verify_command)
    from skillimprover import cli_redact  # imported here: it builds on this module

    cli_redact.register(log_subparsers)

    triggers_parser = subparsers.add_parser("triggers", help="out-of-band trigger checks (plan.md §12 P6)")
    triggers_subparsers = triggers_parser.add_subparsers(dest="triggers_command", required=True)
    check_releases_parser = triggers_subparsers.add_parser(
        "check-releases",
        help="R2.9: check triggers.watch_releases_for for a genuinely new release, and if found, run apply against affected skills — the CI action's entry point",
    )
    check_releases_parser.add_argument("paths", nargs="*", type=Path, help="skill paths to consider (default: config's discovery.scan_paths)")
    check_releases_parser.add_argument("--project-root", default=".", help="project root (default: current directory)")
    check_releases_parser.set_defaults(handler=_run_triggers_check_releases_command)

    # Imported here: these modules build on this one.
    from skillimprover import cli_continuous, cli_delivery, cli_lint, cli_memory, cli_policy, cli_sources

    for module in (cli_continuous, cli_memory, cli_delivery, cli_sources, cli_policy, cli_lint):
        module.register(subparsers)
    _add_provider_flags(subparsers)
    return parser


def _add_provider_flags(subparsers) -> None:
    for parser in subparsers.choices.values():
        nested = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        if nested:
            _add_provider_flags(nested[0])
            continue
        parser.add_argument("--provider", choices=list(PROVIDERS), help="which service runs the models")
        parser.add_argument("--model", help="model name, used for writing, judging and test generation")
        parser.add_argument("--base-url", help="endpoint, for a self-hosted or proxied model")


def _interrupt_on_termination() -> None:
    """So a closed terminal or a stopped CI job reverts an unchecked edit, as Ctrl-C does."""

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    try:
        for name in ("SIGTERM", "SIGHUP"):
            # Only replace the default: `nohup` ignores SIGHUP on purpose.
            if hasattr(signal, name) and signal.getsignal(getattr(signal, name)) == signal.SIG_DFL:
                signal.signal(getattr(signal, name), interrupt)
    except ValueError:  # not the main thread: nothing to install
        pass


def main(argv: list[str] | None = None) -> int:
    _interrupt_on_termination()
    parser = _build_parser()
    args = parser.parse_args(argv)
    for name in ("provider", "model", "base_url"):
        if getattr(args, name, None):
            os.environ[f"SKILLIMP_{name.upper()}"] = getattr(args, name)
    _sweep_leftover_uploads(args)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
