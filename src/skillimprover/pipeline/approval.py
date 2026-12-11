"""Stage 7: Approval — the state-machine gate; deterministic risk_level
floor ahead of any policy/judge signal (plan.md §5 stage 7, §6).

P4 implements `review` mode's real approval decision (a human says
yes/no) and the deterministic risk floor. `pull_request` mode's own
Approval/Apply stage-mapping (P6) lives in `pipeline/pull_request.py`,
not here — it's different enough from this module's synchronous
CLI-prompt flow to deserve its own module; see that module's docstring.
`policy` mode's judge-call auto-apply is **not implemented and has no
assigned phase at all** — plan.md §12's roadmap table never schedules
it into P6, P7, or P8 (an earlier revision of this docstring claimed
"P6 for pull_request/policy," which doesn't match the table's actual
text; corrected here). The autonomy-mode dispatch itself lives in
cli.py, which refuses an unimplemented mode rather than silently
defaulting to one.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timezone

from skillimprover.git_utils import current_user_identity
from skillimprover.models import ApprovalDecision, ChangeType, ProposedDiff, RiskLevel, TestResult
from skillimprover.terminal import printable

_RISK_RANK = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2, RiskLevel.STRUCTURAL: 3}


class ApprovalPrompter(ABC):
    """Dependency inversion — `review` mode's whole safety premise is a
    real human decision, so (unlike Discovery's confirmation table) this
    is not deferred as UX polish; it's implemented for real. Tests
    inject a scripted prompter instead of blocking on stdin."""

    @abstractmethod
    def ask(self, diff: ProposedDiff, test_result: TestResult, risk_level: RiskLevel) -> tuple[bool, str | None]:
        """Returns (approved, reason) — `reason` is free text, mainly
        meaningful on rejection (plan.md §5 Memory detail's
        `rejected_patterns.reason`). `approved=None` asks for changes, with
        `reason` as the feedback."""


class CliApprovalPrompter(ApprovalPrompter):
    """The real `review`-mode prompt: reads a human's decision from
    stdin/stdout."""

    def ask(self, diff: ProposedDiff, test_result: TestResult, risk_level: RiskLevel) -> tuple[bool, str | None]:
        show = lambda text: print(printable(text))  # noqa: E731
        show(f"\n--- Proposed change: {diff.finding.detail} ---")
        show(f"In plain words: {' '.join(diff.reason.split())}")
        if diff.repeat_of:
            show(f"Seen before — {diff.repeat_of}")
        if test_result.new_score < test_result.old_score or test_result.held_out_pass is False:
            show("Warning: the proposed text tested WORSE than the current text.")
        if diff.unsupported:
            show("Warning: no evidence supports this change.")
        for flag in diff.risk_flags:
            show(f"Warning: this edit {flag}.")
        if diff.new_description is not None and not test_result.tests_run:
            show("Not tested: a description decides when the skill is used, and running tasks cannot show that.")
        else:
            show(
                f"tested on {test_result.tests_run} task(s): {test_result.wins} better, {test_result.losses} worse, "
                f"{test_result.ties} same — " + {
                    "better": "the new text did better by more than chance.",
                    "worse": "the new text did WORSE by more than chance.",
                }.get(test_result.verdict, "not enough to show an improvement; read the diff.")
            )
        if test_result.regression_vs_history:
            show("Warning: this scores below the best result this skill has had (regression_vs_history).")
        show(f"risk_level={risk_level.value} change_type={diff.change_type.value}")
        show(f"test: old={test_result.old_score:.2f} new={test_result.new_score:.2f} held_out_pass={test_result.held_out_pass}")
        show(diff.hunk)
        if diff.sources:
            checked = {
                "confirmed": "Every new command, flag and version was found on a cited page; the sentences around them were not checked.",
                "missing": "SOME OF WHAT THIS EDIT ADDS IS NOT ON ANY CITED PAGE (see the warning above).",
                "unreadable": "None of these pages could be opened, so nothing was checked.",
                "nothing": "This edit adds no command, flag or version, so there was nothing to check.",
            }.get(diff.source_check, "They were not checked.")
            show(f"Sources, as summarised by the model. {checked} Open them before you approve:")
            for url, claim in diff.sources:
                show(f"  {url}\n    {' '.join(claim.split())}")
        if test_result.advisory_only:
            show("Scores are advisory only for this change; compare the outputs yourself:")
            for task, old, new in test_result.samples:
                show(f"\n## Task: {task}\n--- current ---\n{old}\n--- proposed ---\n{new}")
        answer = input("Approve this change? [y/N/c = request changes]: ").strip().lower()
        if answer == "y":
            return True, None
        if answer == "c":
            return None, input("What should change? ").strip()
        reason = input("Reason for rejecting (optional): ").strip()
        return False, reason or None


class ApprovalStage:
    """Computes the deterministic risk floor, then asks the prompter.
    Never decides approval itself — that's the human's (or, once P6
    exists, the policy engine's/PR merge's)."""

    def __init__(self, prompter: ApprovalPrompter):
        self._prompter = prompter

    def decide(self, diff: ProposedDiff, test_result: TestResult) -> ApprovalDecision:
        risk_level = self.floor_risk_level(diff, test_result)
        approved, reason = self._prompter.ask(diff, test_result, risk_level)
        return ApprovalDecision(
            approved=bool(approved),
            request_changes=approved is None,
            actor=current_user_identity(),
            at=datetime.now(timezone.utc).isoformat(),
            risk_level=risk_level,
            reason=reason,
        )

    @staticmethod
    def floor_risk_level(diff: ProposedDiff, test_result: TestResult) -> RiskLevel:
        """plan.md §5 stage 7: "floored by a deterministic, non-LLM
        signal ... the judge may raise the floor, never lower it." With
        no judge call in `review` mode, the effective risk_level is the
        more conservative of the writer's own self-reported level and
        this floor.

        A feedback-derived change is always at least HIGH (§7).

        Two of the plan's named floor conditions are not checkable yet
        and are flagged, not silently assumed benign: "touches
        allowed-tools" (Propose, P3, only ever edits body sections, never
        frontmatter) and "a major-version bump" (no semver comparison
        exists)."""
        floor = RiskLevel.LOW
        if diff.change_type is ChangeType.STRUCTURAL:
            floor = RiskLevel.STRUCTURAL
        elif diff.change_type in (ChangeType.DELETION, ChangeType.FEEDBACK_DERIVED, ChangeType.PIPELINE_SELF_EDIT):
            floor = RiskLevel.HIGH
        elif diff.exceeds_size_guard:
            floor = RiskLevel.HIGH
        elif test_result.coverage_of_touched_sections < 1.0:
            floor = RiskLevel.HIGH

        return floor if _RISK_RANK[floor] >= _RISK_RANK[diff.risk_level] else diff.risk_level
