"""`pull_request` autonomy mode (plan.md §6, §12 P6): Approval becomes
"push a tested diff to a new branch and open a PR"; the merge event
*is* the `approved` transition, `actor` set to the merger, not the
tool; Apply becomes a verify-only confirmation of the merge result — it
never writes the tracked file itself. Deliver's `claude_code_project`
no-op-beyond-confirmation (§6's third bullet) isn't exercised here: no
autonomy mode's Deliver step is wired into `cli.py` yet (P5's own
documented deferral, still unresolved as of this phase).

Not part of plan.md §11's literal file list — new, same precedent as
`git_utils.py`/`signing.py`/`budget.py`: `approval.py`'s own module
docstring already names `pull_request` mode as living here-ish ("the
autonomy-mode dispatch itself lives in cli.py"), but the actual PR
mechanics are substantial enough, and different enough from `review`
mode's synchronous CLI-prompt approval, to deserve a dedicated module
rather than bloating `approval.py`/`apply.py`.

**Why one class owns both halves:** plan.md §6 describes Approval's and
Apply's roles in this mode as one coherent mechanism ("what Approval
and Apply each do differently"), and the second half (confirm-the-merge)
only ever runs once the first half (open-or-poll) has detected a merge
— splitting them into two stage classes would just reintroduce the
sequencing `PullRequestFlow` exists to own.

**Why every run re-derives state from the log, not from in-process
state:** a PR can sit open for days across many separate `apply`
invocations — exactly the "stateless-between-invocations CLI" gap
plan.md §6 already corrects for `review` mode's own approval record;
the same correction applies here even more directly.
"""

from __future__ import annotations

import dataclasses
import json
import subprocess
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path

from skillimprover import git_utils
from skillimprover.adapters import FormatAdapter
from skillimprover.git_utils import GitError
from skillimprover.models import (
    BodySection,
    BranchProtectionResult,
    ProposedDiff,
    PullRequestInfo,
    PullRequestState,
    SkillModel,
    TestCase,
)
from skillimprover.pipeline.apply import verify_post_apply
from skillimprover.pipeline.ingest import IngestStage
from skillimprover.pipeline.log import AuditLog
from skillimprover.pipeline.test import TestStage
from skillimprover.state_machine import ChangeState, ChangeStateMachine, FailureReason

_TOOL_ERRORS = (GitError, OSError, ValueError, subprocess.TimeoutExpired)  # gh missing, hung or garbled

_TERMINAL_LOG_STATES = frozenset(
    {"approved", "rejected", "applied", "failed", "post_apply_check", "rolled_back", "rollback_failed"}
)


def _serialize_pre_diff(skill: SkillModel) -> dict:
    """Captures just enough of the *genuinely* pre-diff skill (description
    + body sections) to re-render it as a system prompt later — see
    `_deserialize_pre_diff_skill`'s own docstring for why this is needed
    at all, instead of just re-ingesting the file at confirm time."""
    return {
        "description": skill.description,
        "body_sections": [
            {"id": s.id, "heading": s.heading, "text": s.text, "line_range": list(s.line_range)} for s in skill.body_sections
        ],
    }


def _deserialize_pre_diff_skill(skill: SkillModel, pre_diff: dict | None) -> SkillModel:
    """Reconstructs a stand-in for the *true* pre-diff skill from what
    `_open_new_pr` persisted, for the held-out re-run's "old" side.

    **Why this exists:** on a later `apply` invocation, `old_skill` (the
    `skill` parameter the rest of `_confirm_merge` receives) comes from
    a *fresh* re-ingest of the real file, which — once a merge has
    happened — already reflects the merged content, not what existed
    before the diff. Using it as the held-out re-run's "old" baseline
    would compare the new content against itself, and (confirmed by a
    real, reproducible failure during this phase's own testing) make
    the judge's old-vs-new comparison come out essentially random,
    since `TestStage`'s A/B assignment is randomized and the fake
    judge's "which one is new" heuristic can no longer tell them apart
    when both sides are identical. Only `description`/`body_sections`
    are reconstructed — the only fields `TestStage._run_task`/`_judge`
    actually read — everything else is copied from the live `skill` so
    the object is otherwise well-formed."""
    if pre_diff is None:
        return skill
    sections = [
        BodySection(id=s["id"], heading=s.get("heading"), text=s["text"], line_range=tuple(s.get("line_range", (0, 0))))
        for s in pre_diff.get("body_sections", [])
    ]
    return SkillModel(
        skill_id=skill.skill_id,
        name=skill.name,
        format=skill.format,
        source=skill.source,
        description=pre_diff.get("description", skill.description),
        triggers=skill.triggers,
        tools_allowed=skill.tools_allowed,
        dependencies=skill.dependencies,
        body_sections=sections,
        assets=skill.assets,
        tests=skill.tests,
        content_hash=skill.content_hash,
        last_verified_date=skill.last_verified_date,
        ingest_status=skill.ingest_status,
        ingest_warnings=skill.ingest_warnings,
    )


class PullRequestGateway(ABC):
    """Dependency inversion (same shape as `ModelGateway`) — the
    GitHub-specific half of this mode (open a PR, check its merge
    status, read branch protection) is real, paid-for, network/auth-
    dependent work that tests substitute with a fake instead of hitting
    a live GitHub remote."""

    @abstractmethod
    def check_branch_protection(self, repo_root: Path, base_branch: str) -> BranchProtectionResult: ...

    @abstractmethod
    def open_pr(self, repo_root: Path, branch_name: str, base_branch: str, title: str, body: str) -> PullRequestInfo: ...

    @abstractmethod
    def get_status(self, repo_root: Path, pr: PullRequestInfo) -> PullRequestInfo:
        """Returns a refreshed `PullRequestInfo` — `state`/`merged_by`/
        `merged_at` reflect the PR's *current* real state, not what it
        was when opened."""


class GhPullRequestGateway(PullRequestGateway):
    """Real GitHub interaction via the user's own already-authenticated
    `gh` CLI — never stores or requests credentials itself (plan.md §9's
    same principle, applied here). **Cannot be exercised live in this
    environment** (no GitHub remote/auth available) — the same
    documented constraint as `adapters/github.py`'s live-remote-clone
    gap and `ClaudeApiDeliveryAdapter`'s live API calls (P5);
    `PullRequestFlow`'s own tests inject `FakePullRequestGateway`
    instead, same pattern throughout this project.

    **"Self-merge is disallowed," flagged rather than assumed:** GitHub's
    branch-protection API has no single, well-documented boolean field
    named anything like that. The closest real, inspectable signals are
    `required_pull_request_reviews.required_approving_review_count >= 1`
    (a reviewer other than the author must approve) and
    `enforce_admins.enabled` (the rule isn't bypassable by repo admins,
    which is the closest approximation to "disallowed" GitHub's API
    actually exposes) — both checked below, but this is an
    approximation of plan.md's stated requirement, not a verified match
    to a documented "self-merge" setting, and is called out here rather
    than silently assumed correct."""

    def check_branch_protection(self, repo_root: Path, base_branch: str) -> BranchProtectionResult:
        repo_slug = self._repo_slug(repo_root)
        result = subprocess.run(
            ["gh", "api", f"repos/{repo_slug}/branches/{base_branch}/protection"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            return BranchProtectionResult(ok=False, reason=f"branch protection could not be read for {base_branch}: {result.stderr.strip()}")
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError:
            return BranchProtectionResult(ok=False, reason="branch protection response was not valid JSON")

        required_reviews = (data.get("required_pull_request_reviews") or {}).get("required_approving_review_count", 0)
        if not required_reviews:
            return BranchProtectionResult(ok=False, reason=f"{base_branch} has no required-reviewer rule enforced")
        enforce_admins = (data.get("enforce_admins") or {}).get("enabled", False)
        if not enforce_admins:
            return BranchProtectionResult(ok=False, reason=f"{base_branch} does not enforce its protection rule against admins/self-merge")
        return BranchProtectionResult(ok=True)

    def open_pr(self, repo_root: Path, branch_name: str, base_branch: str, title: str, body: str) -> PullRequestInfo:
        result = subprocess.run(
            ["gh", "pr", "create", "--title", title, "--body", body, "--head", branch_name, "--base", base_branch],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            raise GitError(f"gh pr create failed: {result.stderr.strip()}")
        return PullRequestInfo(branch_name=branch_name, base_branch=base_branch, url=result.stdout.strip(), state=PullRequestState.OPEN)

    def get_status(self, repo_root: Path, pr: PullRequestInfo) -> PullRequestInfo:
        result = subprocess.run(
            ["gh", "pr", "view", pr.branch_name, "--json", "state,mergedBy,mergedAt,number,url"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            raise GitError(f"gh pr view failed: {result.stderr.strip()}")
        data = json.loads(result.stdout)
        state_raw = str(data.get("state", "OPEN")).upper()
        state = {
            "MERGED": PullRequestState.MERGED,
            "CLOSED": PullRequestState.CLOSED_UNMERGED,
        }.get(state_raw, PullRequestState.OPEN)
        return PullRequestInfo(
            branch_name=pr.branch_name,
            base_branch=pr.base_branch,
            number=str(data.get("number")) if data.get("number") is not None else pr.number,
            url=data.get("url") or pr.url,
            state=state,
            merged_by=(data.get("mergedBy") or {}).get("login"),
            merged_at=data.get("mergedAt"),
        )

    @staticmethod
    def _repo_slug(repo_root: Path) -> str:
        result = subprocess.run(
            ["gh", "repo", "view", "--json", "nameWithOwner"], cwd=repo_root, capture_output=True, text=True, timeout=30
        )
        if result.returncode != 0:
            raise GitError(f"gh repo view failed: {result.stderr.strip()}")
        return json.loads(result.stdout)["nameWithOwner"]


class PullRequestTracker:
    """Finds "is there already an open PR for this skill+change" by
    reading the audit log back — never trusted in-process state (see
    module docstring). Matches on `hunk_shape` (`ProposedDiff.shape()`),
    the same stable-enough signature Memory already uses for
    rejected/approved patterns, since a later invocation's freshly
    re-run Propose/Test is not guaranteed byte-identical for "the same"
    underlying finding."""

    def __init__(self, log: AuditLog):
        self._log = log

    def find_open(self, skill_name: str, shape: str) -> tuple[str, PullRequestInfo, str, dict | None] | None:
        """Returns `(change_id, pr_info, expected_content_hash, pre_diff)`
        — `expected_content_hash` is the content_hash captured at the
        moment the diff was actually committed to the PR branch (see
        `_open_new_pr`), the baseline a later merge is checked against;
        `pre_diff` is what `_deserialize_pre_diff_skill` needs for the
        held-out re-run's "old" baseline."""
        entries = self._log.read_all()
        candidate_index = None
        candidate = None
        for index, entry in enumerate(entries):
            if (
                entry.get("mode") == "pull_request"
                and entry.get("state") == "awaiting_approval"
                and entry.get("skill") == skill_name
                and entry.get("hunk_shape") == shape
            ):
                candidate_index, candidate = index, entry

        if candidate is None:
            return None

        change_id = candidate["change_id"]
        for later in entries[candidate_index + 1 :]:
            if later.get("change_id") == change_id and later.get("state") in _TERMINAL_LOG_STATES:
                return None  # already resolved in a prior run — not "open" any more

        pr_raw = candidate.get("pr") or {}
        info = PullRequestInfo(
            branch_name=pr_raw.get("branch_name"),
            base_branch=pr_raw.get("base_branch"),
            number=pr_raw.get("number"),
            url=pr_raw.get("url"),
        )
        return change_id, info, candidate.get("expected_content_hash"), candidate.get("pre_diff")


@dataclasses.dataclass(frozen=True)
class PullRequestOutcome:
    state: ChangeState
    reason: FailureReason | None = None
    pr: PullRequestInfo | None = None
    skill: SkillModel | None = None
    detail: str | None = None
    log_entries: list[dict] = dataclasses.field(default_factory=list)


class PullRequestFlow:
    """Owns `pull_request` mode's entire Approval+Apply stage mapping
    (plan.md §6). Depends on a `PullRequestGateway`, a
    `PullRequestTracker`, an `IngestStage` (re-ingesting the real,
    merged file — read-only), a `TestStage` (the held-out re-run), and
    an `AuditLog` — dependency inversion throughout, same as every
    other pipeline stage in this project."""

    def __init__(
        self,
        gateway: PullRequestGateway,
        tracker: PullRequestTracker,
        ingest: IngestStage,
        test: TestStage,
        log: AuditLog,
        *,
        tool_version: str,
    ):
        self._gateway = gateway
        self._tracker = tracker
        self._ingest = ingest
        self._test = test
        self._log = log
        self._tool_version = tool_version

    def run(
        self,
        skill: SkillModel,
        diff: ProposedDiff,
        held_out_test: TestCase | None,
        change_id: str,
        format_adapter: FormatAdapter,
    ) -> PullRequestOutcome:
        if git_utils.leaves_its_repository(skill.source.file):
            return self._pr_fail(change_id, skill, FailureReason.CONFLICT, "the skill file links outside its repository")
        repo_root = git_utils.find_repo_root(skill.source.file)
        if repo_root is None:
            return PullRequestOutcome(
                state=ChangeState.FAILED,
                reason=FailureReason.NOT_IN_GIT_REPO,
                detail="no git repo found — pull_request mode needs one to branch/PR against",
            )

        shape = diff.shape()
        existing = self._tracker.find_open(skill.name, shape)
        if existing is None:
            return self._open_new_pr(skill, diff, repo_root, change_id, format_adapter)

        existing_change_id, pr, expected_content_hash, pre_diff = existing
        return self._check_existing(skill, diff, held_out_test, existing_change_id, pr, repo_root, expected_content_hash, pre_diff)

    # --- Approval's action in this mode: open the PR -----------------

    def _open_new_pr(self, skill: SkillModel, diff: ProposedDiff, repo_root: Path, change_id: str, format_adapter: FormatAdapter) -> PullRequestOutcome:
        base_branch = git_utils.current_branch(repo_root)
        if base_branch == "HEAD":
            return self._pr_fail(change_id, skill, FailureReason.CONFLICT, "HEAD is detached: check out the branch the PR should target")
        try:
            protection = self._gateway.check_branch_protection(repo_root, base_branch)
        except _TOOL_ERRORS as exc:
            return self._pr_fail(change_id, skill, FailureReason.ADAPTER_WRITE_ERROR, f"could not check branch protection: {exc}")
        if not protection.ok:
            return PullRequestOutcome(
                state=ChangeState.TESTED,
                detail=(
                    f"pull_request mode refused this run: {protection.reason} — the mode is not disabled, "
                    "only blocked until branch protection is restored"
                ),
            )

        if not git_utils.is_working_tree_clean(repo_root, skill.source.file):
            return self._pr_fail(change_id, skill, FailureReason.DIRTY_WORKING_TREE, "uncommitted changes present before opening a PR")

        branch_name = f"skillimp/{git_utils.branch_slug(skill.name)}-{change_id[-8:]}"
        try:
            git_utils.create_branch(repo_root, branch_name)
        except GitError as exc:
            return self._pr_fail(change_id, skill, FailureReason.ADAPTER_WRITE_ERROR, f"could not create branch {branch_name}: {exc}")

        try:
            format_adapter.write(skill, diff)
            git_utils.commit_paths(repo_root, [skill.source.file], f"skillimp: {diff.reason}")
            # Captured *here*, while still checked out on the branch,
            # right after the commit that will actually be merged later
            # — this is the real, exact byte-for-byte content Test (6)
            # tested and the PR carries, used as the baseline a later
            # merge is checked against. Deliberately not reconstructed
            # at confirm-time from a fresh re-ingest of `skill`: `skill`
            # at confirm-time may itself already reflect whatever the
            # merge actually brought in (including untouched sections),
            # which would silently make a conflict outside
            # `touched_sections` invisible to the comparison — the same
            # mistake `version_before`-style CAS checks elsewhere in
            # this project exist specifically to avoid.
            expected_content_hash = self._ingest.reread(skill).content_hash
        except (GitError, OSError) as exc:
            try:
                git_utils.checkout_head(repo_root, skill.source.file)  # a half-written file must not follow us back
            finally:
                git_utils.checkout_branch(repo_root, base_branch)
            return self._pr_fail(change_id, skill, FailureReason.ADAPTER_WRITE_ERROR, f"could not commit the diff onto {branch_name}: {exc}")

        git_utils.checkout_branch(repo_root, base_branch)  # the tracked file on base_branch is untouched until a real merge
        git_utils.push_branch_best_effort(repo_root, branch_name)

        try:
            pr = self._gateway.open_pr(repo_root, branch_name, base_branch, title=f"skillimp: {diff.reason}", body=diff.hunk)
        except _TOOL_ERRORS as exc:
            return self._pr_fail(change_id, skill, FailureReason.ADAPTER_WRITE_ERROR, f"branch {branch_name} is committed but the PR could not be opened: {exc}")
        entry = self._log.append(
            self._entry(
                change_id,
                skill,
                state="awaiting_approval",
                mode="pull_request",
                hunk_shape=diff.shape(),
                expected_content_hash=expected_content_hash,
                pre_diff=_serialize_pre_diff(skill),
                pr={"branch_name": pr.branch_name, "base_branch": pr.base_branch, "number": pr.number, "url": pr.url},
            )
        )
        return PullRequestOutcome(
            state=ChangeState.AWAITING_APPROVAL, pr=pr, log_entries=[entry], detail=f"opened PR for branch {branch_name}; awaiting merge"
        )

    # --- Checking a PR this flow already knows about ------------------

    def _check_existing(
        self,
        skill: SkillModel,
        diff: ProposedDiff,
        held_out_test: TestCase | None,
        change_id: str,
        pr: PullRequestInfo,
        repo_root: Path,
        expected_content_hash: str | None,
        pre_diff: dict | None,
    ) -> PullRequestOutcome:
        try:
            refreshed = self._gateway.get_status(repo_root, pr)
        except _TOOL_ERRORS as exc:
            return PullRequestOutcome(state=ChangeState.AWAITING_APPROVAL, pr=pr, detail=f"could not check the PR: {exc}")

        if refreshed.state is PullRequestState.OPEN:
            return PullRequestOutcome(state=ChangeState.AWAITING_APPROVAL, pr=refreshed, detail=f"PR for branch {refreshed.branch_name} is still open; awaiting merge")

        if refreshed.state is PullRequestState.CLOSED_UNMERGED:
            entry = self._log.append(
                self._entry(change_id, skill, state="rejected", mode="pull_request", actor=refreshed.merged_by or "unknown", reason="pr_closed_without_merge")
            )
            return PullRequestOutcome(state=ChangeState.REJECTED, pr=refreshed, log_entries=[entry], detail="PR was closed without merging")

        return self._confirm_merge(skill, diff, held_out_test, change_id, refreshed, expected_content_hash, pre_diff)

    # --- Apply's action in this mode: verify-only confirmation --------

    def _confirm_merge(
        self,
        old_skill: SkillModel,
        diff: ProposedDiff,
        held_out_test: TestCase | None,
        change_id: str,
        pr: PullRequestInfo,
        expected_content_hash: str | None,
        pre_diff: dict | None,
    ) -> PullRequestOutcome:
        machine = ChangeStateMachine(ChangeState.AWAITING_APPROVAL)
        entries: list[dict] = []

        machine.transition(ChangeState.APPROVED)
        actor = pr.merged_by or "unknown"
        entries.append(
            self._log.append(self._entry(change_id, old_skill, state="approved", mode="pull_request", actor=actor, at=pr.merged_at or self._now()))
        )

        try:
            actual_skill = self._ingest.ingest(old_skill.source.file)
        except OSError as exc:
            machine.transition(ChangeState.FAILED)
            entries.append(self._log.append(self._entry(change_id, old_skill, state="failed", mode="pull_request", reason=FailureReason.ADAPTER_WRITE_ERROR.value, detail=str(exc))))
            return PullRequestOutcome(state=ChangeState.FAILED, reason=FailureReason.ADAPTER_WRITE_ERROR, pr=pr, log_entries=entries)

        if actual_skill.content_hash != expected_content_hash:
            machine.transition(ChangeState.FAILED)
            entries.append(
                self._log.append(
                    self._entry(
                        change_id,
                        old_skill,
                        state="failed",
                        mode="pull_request",
                        reason=FailureReason.CONFLICT.value,
                        detail="merged content does not match what Test (stage 6) actually tested — an extra commit landed on the PR branch after Test ran",
                    )
                )
            )
            return PullRequestOutcome(state=ChangeState.FAILED, reason=FailureReason.CONFLICT, pr=pr, log_entries=entries)

        machine.transition(ChangeState.APPLIED)
        entries.append(
            self._log.append(
                self._entry(change_id, old_skill, state="applied", mode="pull_request", apply_phase="confirmed", actor=pr.merged_by or "unknown", version_after=actual_skill.content_hash)
            )
        )

        machine.transition(ChangeState.POST_APPLY_CHECK)
        true_pre_diff_skill = _deserialize_pre_diff_skill(old_skill, pre_diff)
        problem = verify_post_apply(self._test, actual_skill, diff, true_pre_diff_skill, held_out_test)
        if problem is None:
            entries.append(self._log.append(self._entry(change_id, old_skill, state="post_apply_check", mode="pull_request", result="passed")))
            return PullRequestOutcome(state=ChangeState.POST_APPLY_CHECK, pr=pr, skill=actual_skill, log_entries=entries)

        # Deliberately not an automatic revert: the content already
        # landed via a real merge commit, possibly on a shared branch.
        # Auto-reverting that is a history-rewriting git operation
        # (`git revert`/`git reset --hard`) the user's own standing rule
        # requires confirming every time — unlike `review` mode's
        # revert of an uncommitted working-tree write, which is always
        # safe and local. Reported as `rollback_failed` ("requires
        # mandatory human intervention") rather than attempting a risky
        # revert, or calling it `rolled_back` when nothing was reverted.
        machine.transition(ChangeState.ROLLBACK_FAILED)
        entries.append(
            self._log.append(
                self._entry(
                    change_id,
                    old_skill,
                    state="rollback_failed",
                    mode="pull_request",
                    reason=f"post_apply_check failed after merge ({problem}); automatic revert of a merged PR is not attempted — revert manually",
                )
            )
        )
        return PullRequestOutcome(state=ChangeState.ROLLBACK_FAILED, pr=pr, skill=actual_skill, log_entries=entries)

    def _pr_fail(self, change_id: str, skill: SkillModel, reason: FailureReason, detail: str) -> PullRequestOutcome:
        entry = self._log.append(self._entry(change_id, skill, state="failed", mode="pull_request", reason=reason.value, detail=detail))
        return PullRequestOutcome(state=ChangeState.FAILED, reason=reason, log_entries=[entry], detail=detail)

    def _entry(self, change_id: str, skill: SkillModel, **fields) -> dict:
        return {
            "change_id": change_id,
            "ts": self._now(),
            "skill": skill.name,
            "skill_id": skill.skill_id,
            "version_before": skill.content_hash,
            "tool_version": self._tool_version,
            **fields,
        }

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()
