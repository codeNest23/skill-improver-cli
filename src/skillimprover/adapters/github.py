"""GitHub repo adapter: scratch-worktree clone/pull, dirty/mid-merge
precondition checks before read and again before Apply, commit-on-a-branch
write-back (plan.md §4's format-adapter table, row 4; §5 stage 8's
dirty_working_tree failure mode).

**Scope boundary, not an oversight:** this operates on a repo that is
*already cloned locally* — plan.md's own "clone/pull to a scratch
worktree" describes fetching from a *remote*, which needs real network
access and the user's git credentials. Cloning a fresh remote repo is a
separate, higher-risk capability (real network I/O, real auth) that
can't be meaningfully verified without one — the same judgment call P3
made for the live Skills-API test harness and P4 made for `git_utils`
itself only ever using the user's *already-authenticated* `git`/`gh`.
What's implemented for real: the dirty/mid-merge precondition checks
(both times, read and write), and real branch-create + commit, with push
as an explicit best-effort step that degrades to "a manual next step,"
never a hard failure (plan.md §9: "the tool never stores or requests
git credentials itself").
"""

from __future__ import annotations

import dataclasses
import uuid
from pathlib import Path

from skillimprover import git_utils
from skillimprover.adapters import FormatAdapter
from skillimprover.adapters.skill_md import SkillMdAdapter
from skillimprover.models import ProposedDiff, SkillModel


class DirtyWorkingTreeError(Exception):
    """plan.md §4: dirty or mid-merge/mid-rebase aborts "before Ingest
    reads anything... rather than silently reading on top of
    uncommitted human work." Raised, not silently ignored or
    auto-stashed."""


class GithubAdapter(FormatAdapter):
    def __init__(self, inner: FormatAdapter | None = None, *, only_under: Path | None = None):
        self._inner = inner or SkillMdAdapter()
        self._only_under = only_under  # set for the CLI: only repositories this tool cloned

    def can_handle(self, path: Path) -> bool:
        path = Path(path)
        if self._only_under is not None and self._only_under.resolve() not in path.resolve().parents:
            return False
        return git_utils.find_repo_root(path) is not None and self._inner.can_handle(path)

    def read(self, path: Path) -> SkillModel:
        path = Path(path)
        repo_root = git_utils.find_repo_root(path)
        self._check_preconditions(repo_root, path)
        skill = self._inner.read(path)
        skill.source = dataclasses.replace(skill.source, kind="git_repo", repo_root=repo_root)  # keeps the markers
        return skill

    def write(self, skill: SkillModel, diff: ProposedDiff) -> None:
        repo_root = skill.source.repo_root
        # Re-checked, not reused from read() — "time may have passed since the read" (plan.md §4).
        self._check_preconditions(repo_root, skill.source.path)

        branch_name = f"skillimp/{git_utils.branch_slug(skill.name)}-{uuid.uuid4().hex[:8]}"
        git_utils.create_branch(repo_root, branch_name)
        self._inner.write(skill, diff)
        git_utils.commit_paths(repo_root, [skill.source.path], message=f"skillimp: {diff.reason}")

    def push_best_effort(self, skill: SkillModel, branch_name: str) -> bool:
        """Exposed separately from `write()` — pushing needs the branch
        name `write()` generated internally, and a caller (Deliver, §9)
        may want to report a failed push as its own, non-fatal outcome
        rather than have it silently swallowed inside `write()`."""
        return git_utils.push_branch_best_effort(skill.source.repo_root, branch_name)

    def _check_preconditions(self, repo_root: Path, path: Path) -> None:
        if git_utils.is_mid_merge_or_rebase(repo_root):
            raise DirtyWorkingTreeError(f"{repo_root} is mid-merge or mid-rebase")
        if not git_utils.is_working_tree_clean(repo_root, path):
            raise DirtyWorkingTreeError(f"{path} has uncommitted changes")
