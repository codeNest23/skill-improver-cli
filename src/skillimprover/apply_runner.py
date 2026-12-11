"""Orchestrates Approval -> Apply -> Deliver -> Log (stages 7-10) on top of a
SkillAuditRunner's stages 1-6. Every optional collaborator that is left out
switches its behavior off."""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from skillimprover.budget import BudgetExceededError
from skillimprover.gateway import GatewayError
from skillimprover.locks import LockWaitTimeout
from skillimprover.models import (
    ApprovalDecision, ChangeType, Finding, FindingCategory, ProposedDiff, ResearchResult, RiskLevel, SkillModel,
    TestResult,
)
from skillimprover.pipeline.ingest import NoAdapterError
from skillimprover.pipeline.apply import ApplyOutcome
from skillimprover.state_machine import ChangeState, FailureReason

_MAX_REVISIONS = 3
_LIVE = (ChangeState.POST_APPLY_CHECK.value, ChangeState.DELIVERED.value, ChangeState.ROLLBACK_FAILED.value)


@dataclass
class ChangeOutcome:
    """One finding's outcome after Approval (and, if approved, Apply).
    `detail` is a generic status message that is not a rejection reason."""

    skill: SkillModel
    diff: ProposedDiff
    test_result: TestResult
    state: str
    change_id: str | None = None
    approval_reason: str | None = None
    apply_outcome: ApplyOutcome | None = None
    detail: str | None = None


class ApplyRunner:
    """`mode` is `review`, `dry_run`, `pull_request` or `policy`.
    `autonomy.mode` is read only here, the one place a write can happen."""

    def __init__(
        self,
        audit_runner,
        approval,
        apply,
        memory,
        *,
        mode: str,
        pull_request_flow=None,
        format_adapter=None,
        journal=None,
        changelog=None,
        policy=None,
        deliverer=None,
        smoke_test: bool = True,
        verify_log=None,
        cache_dir: Path | None = None,
    ):
        if mode not in ("review", "dry_run", "pull_request", "policy"):
            raise ValueError(f"unknown autonomy.mode {mode!r}")
        if mode == "pull_request" and (pull_request_flow is None or format_adapter is None):
            raise ValueError("pull_request mode requires both pull_request_flow and format_adapter")
        if mode == "policy" and (policy is None or journal is None):
            raise ValueError("policy mode requires a policy engine and an audit log")
        self._audit_runner = audit_runner
        self._approval = approval
        self._apply = apply
        self._memory = memory
        self._mode = mode
        self._pull_request_flow = pull_request_flow
        self._format_adapter = format_adapter
        self._journal = journal
        self._changelog = changelog
        self._policy = policy
        self._deliverer = deliverer
        self._smoke_test = smoke_test
        self._verify_log = verify_log
        self._cache_dir = cache_dir
        self.errors: list[str] = []
        self.notes: list[str] = []

    def run(self, paths: list[Path]) -> list[ChangeOutcome]:
        outcomes: list[ChangeOutcome] = []
        for path in paths:
            result, handled = self.run_one(path)
            error = result.error or result.research_error or result.propose_test_error
            if error:
                self.errors.append(f"{path}: {error}")
            self.notes.extend(f"{path}: no edit proposed for: {detail}" for detail in getattr(result, "no_edit", []))
            outcomes.extend(handled)
        return outcomes

    def run_one(self, path: Path):
        """Audit through Apply for one skill, holding its lock throughout."""
        from skillimprover.cli import SkillAuditResult

        try:
            with self._audit_runner.locked(path):
                if self._mode != "dry_run" and self._verify_log:
                    verification = self._verify_log()
                    if not verification.ok:  # plan.md §6: verify before trusting any logged state
                        return SkillAuditResult(path=path, error=f"audit log is untrusted at entry "
                                                f"{verification.broken_at}: {verification.reason}"), []
                self._just_closed: set[str] = set()
                settled = self._settle(path) if self._mode == "pull_request" else []
                [result] = self._audit_runner.run([path])
                if result.error or not result.skill:
                    return result, settled
                self._record_run(result)
                handled: list[ChangeOutcome] = list(settled)
                original = result.skill
                written = None  # the hash this run has left the file at
                for proposal, research in zip(result.proposals, result.research_results):
                    if proposal is None or proposal.diff.shape() in self._just_closed:
                        continue  # a reviewer just said no to this one
                    if written is not None and self._overlaps(proposal.diff, original, result.skill):
                        proposal = self._redo(result, research)  # written for text that has changed
                        if proposal is None:
                            continue
                    handled.append(self._handle_one(result, proposal, research, written))
                    outcome = handled[-1]
                    # A cloned repository gets one branch per edit, each from the base: nothing to carry over.
                    if (self._mode in ("review", "policy") and result.skill.source.kind != "git_repo"
                            and outcome.state in _LIVE and outcome.apply_outcome and outcome.apply_outcome.skill):
                        written = outcome.apply_outcome.skill.content_hash
                        result.skill = self._audit_runner.ingest(path)
                return result, handled
        except LockWaitTimeout as exc:
            return SkillAuditResult(path=path, error=str(exc)), []

    def _settle(self, path: Path) -> list[ChangeOutcome]:
        """Confirms or closes pull requests opened by earlier runs."""
        try:
            skill = self._audit_runner.ingest(path)
        except (NoAdapterError, OSError):
            return []  # the audit reports it
        outcomes = []
        now = datetime.now(timezone.utc).isoformat()
        for shape, pr in self._pull_request_flow.settle(skill):
            if pr.state is ChangeState.AWAITING_APPROVAL:
                if pr.detail and "pull" in pr.detail:
                    print(pr.detail)
                continue
            if pr.state is ChangeState.REJECTED:
                self._just_closed.add(shape)
                self._memory.record_rejection(skill.skill_id, shape, "pr_closed_without_merge", now)
            elif pr.state is ChangeState.POST_APPLY_CHECK:
                self._memory.record_approval(skill.skill_id, shape, "pull request merged", now)
            diff = ProposedDiff(Finding(FindingCategory.DRIFT, "pull request opened earlier", "low"), "", [], "", [],
                                RiskLevel.LOW, ChangeType.DESCRIPTION, {})
            outcome = ChangeOutcome(skill, diff, TestResult(0.0, 0.0, "", None, 1.0), pr.state.value, detail=pr.detail)
            self._write_changelog(outcome)
            outcomes.append(outcome)
        return outcomes

    @staticmethod
    def _overlaps(diff, original: SkillModel, current: SkillModel) -> bool:
        before = {s.id: s.text for s in original.body_sections}
        now = {s.id: s.text for s in current.body_sections}
        moved = any(now.get(sid) != before.get(sid) for sid in diff.new_text_by_section)
        return moved or (diff.new_description is not None and original.description != current.description)

    def _redo(self, result, research):
        try:
            outcome = self._audit_runner.repropose(result, research, "An earlier approved edit changed this text.")
        except (GatewayError, BudgetExceededError) as exc:
            self.errors.append(f"{result.path}: could not rewrite a later edit: {exc}")
            return None
        if outcome is None:
            self.notes.append(f"{result.path}: already covered by an earlier edit: {research.finding.detail}")
        return outcome

    def _record_run(self, result) -> None:
        if self._mode == "dry_run":
            return
        skill = result.skill
        if self._cache_dir:  # plan.md §4: a cache for diffing, never the system of record
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            (self._cache_dir / f"{skill.skill_id}.json").write_text(
                json.dumps(asdict(skill), indent=2, default=str), encoding="utf-8"
            )
        if self._journal:
            for item in result.suppressed:
                self._journal.event(skill, "finding_suppressed", detail=item)
            for research in result.research_results:
                if research.knowledge_reused:
                    self._journal.event(skill, "knowledge_reused", detail=research.finding.detail)

    def _handle_one(self, result, outcome, research: ResearchResult, written: str | None = None) -> ChangeOutcome:
        skill, diff, test_result = result.skill, outcome.diff, outcome.test_result
        if self._mode == "dry_run":
            return ChangeOutcome(skill, diff, test_result, "dry_run_preview")
        change_id = f"chg_{uuid.uuid4().hex[:12]}"
        if test_result.status == "error":  # plan.md §5 stage 6: a harness failure gates like a failed test
            if self._journal:
                self._journal.event(skill, "failed", change_id=change_id,
                                    reason=FailureReason.TEST_HARNESS_ERROR.value, detail=test_result.judge_notes)
            return ChangeOutcome(skill, diff, test_result, ChangeState.FAILED.value, change_id,
                                 detail=f"{FailureReason.TEST_HARNESS_ERROR.value}: {test_result.judge_notes}")
        if self._mode == "pull_request":
            return self._pull_request(skill, outcome, research, change_id)

        try:
            approval, outcome = self._decide(change_id, result, outcome, research)
        except OSError as exc:  # plan.md §5 stage 10: nothing counts as done until it is logged
            return ChangeOutcome(skill, diff, test_result, ChangeState.FAILED.value, change_id,
                                 detail=f"{FailureReason.LOG_PRECONDITION_FAILED.value}: {exc}")
        diff, test_result = outcome.diff, outcome.test_result
        if approval is None:
            return ChangeOutcome(skill, diff, test_result, ChangeState.AWAITING_APPROVAL.value, change_id,
                                 detail="no policy rule matched and nobody is there to ask")
        if test_result.tests_run:  # nothing ran, so there is no score to remember
            self._memory.record_baseline(skill.skill_id, test_result.new_score, approval.at)
        if not approval.approved:
            self._memory.record_rejection(skill.skill_id, diff.shape(), approval.reason or "rejected via CLI", approval.at)
            return ChangeOutcome(skill, diff, test_result, ChangeState.REJECTED.value, change_id, approval.reason)

        self._memory.record_approval(skill.skill_id, diff.shape(), diff.reason, approval.at)
        held_out = outcome.held_out_tests[0] if self._smoke_test and outcome.held_out_tests else None
        applied = self._apply.apply(skill, diff, approval, change_id, held_out, written_by_us=written)
        handled = ChangeOutcome(skill, diff, test_result, applied.state.value, change_id, apply_outcome=applied)
        if applied.state is ChangeState.POST_APPLY_CHECK and self._deliverer:
            handled.state, handled.detail = self._deliverer.after_apply(change_id, applied.skill, skill)
        if handled.state in (ChangeState.ROLLED_BACK.value, ChangeState.FAILED.value):
            self._memory.retract_approval(skill.skill_id, diff.shape())
        self._write_changelog(handled)
        return handled

    def _decide(self, change_id: str, result, outcome, research):
        """Returns (decision or None if it must wait, the outcome decided on).
        A request for changes re-proposes and asks again."""
        skill = result.skill
        for revision in range(_MAX_REVISIONS + 1):
            diff, test_result = outcome.diff, outcome.test_result
            if self._journal:
                self._journal.proposed(change_id, skill, diff, research)
                self._journal.tested(change_id, skill, test_result)
                self._journal.awaiting_approval(change_id, skill)
            if self._policy:
                decision = self._policy.decide(skill, diff, test_result, research.evidence)
                if decision is None and not self._policy.can_ask():
                    return None, outcome
                decision = decision or self._approval.decide(diff, test_result)
            else:
                decision = self._approval.decide(diff, test_result)
            if decision.request_changes and revision < _MAX_REVISIONS:
                if self._journal:
                    self._journal.event(skill, "proposed", change_id=change_id, detail=f"changes requested: {decision.reason}")
                try:
                    revised = self._audit_runner.repropose(result, research, decision.reason or "")
                except (GatewayError, BudgetExceededError) as exc:
                    print(f"Could not make a new edit: {exc}")
                    revised = None
                if revised is None:
                    print("The model produced no different edit; showing the same one again.")
                outcome = revised or outcome
                continue
            if decision.request_changes:
                decision = ApprovalDecision(False, decision.actor, decision.at, decision.risk_level, "revision limit reached")
            if self._journal:
                self._journal.decided(
                    change_id, skill, approved=decision.approved, actor=decision.actor, at=decision.at,
                    risk_level=decision.risk_level.value, detail=decision.reason,
                )
            return decision, outcome

    def _pull_request(self, skill, outcome, research, change_id: str) -> ChangeOutcome:
        """The PR flow logs its own transitions. The proposal's detail is added
        on the run that opens the PR (a later run may word it differently), and
        memory is updated once the PR is decided."""
        diff = outcome.diff
        held_out = outcome.held_out_tests[0] if self._smoke_test and outcome.held_out_tests else None
        pr = self._pull_request_flow.run(
            skill, diff, held_out_test=held_out, change_id=change_id, format_adapter=self._format_adapter
        )
        handled = ChangeOutcome(skill, diff, outcome.test_result, pr.state.value, change_id, detail=pr.detail)
        if pr.state is ChangeState.AWAITING_APPROVAL and pr.log_entries and self._journal:
            opened_id = pr.log_entries[0]["change_id"]
            self._journal.proposed(opened_id, skill, diff, research)
            self._journal.tested(opened_id, skill, outcome.test_result)
        now = datetime.now(timezone.utc).isoformat()
        if pr.state is ChangeState.REJECTED:
            self._memory.record_rejection(skill.skill_id, diff.shape(), "pr_closed_without_merge", now)
        elif pr.state is ChangeState.POST_APPLY_CHECK:
            self._memory.record_approval(skill.skill_id, diff.shape(), diff.reason, now)
        self._write_changelog(handled)
        return handled

    def _write_changelog(self, handled: ChangeOutcome) -> None:
        if not (self._journal and self._changelog) or handled.state not in _LIVE:
            return
        try:
            self._changelog.write(self._journal.entries())
        except OSError as exc:  # the change is logged; the mirror is regenerated next time
            handled.detail = f"{handled.detail or ''} (changelog not written: {exc})".strip()
