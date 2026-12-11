"""Minimal, real git plumbing — not part of plan.md §11's literal file
list, added because Apply (P4), the GitHub adapter (P5), and
`pull_request` autonomy mode (P6) all need the same small set of git
operations: find the repo a path lives in, check it's clean, restore a
path from HEAD, branch/commit/best-effort push (P5), and switch
branches/merge/read the current branch (P6, for the PR-is-the-approval
flow). One focused module beats duplicating `subprocess` calls per stage.

Shells out to the real `git` binary (verified present, AGENTS.md) rather
than a Python git library — these are three simple, well-understood
plumbing commands, not a reason to add a dependency.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path


class GitError(Exception):
    """A git subprocess call itself failed (nonzero exit) — distinct
    from "this path isn't in a repo" or "the tree is dirty," which are
    normal, expected outcomes callers check for, not errors."""


def find_repo_root(path: Path) -> Path | None:
    """Walks up from `path` looking for a `.git` directory. Returns None
    if `path` isn't inside a git working tree at all — Apply treats that
    as a hard precondition failure (plan.md's rollback mechanism assumes
    "the prior git commit" exists; there is nothing to roll back to
    otherwise)."""
    current = path.resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def leaves_its_repository(path: Path) -> bool:
    """True if reaching `path` follows a link out of the repository that holds
    the link, whether the link is the file or a folder on the way. A link from a
    folder that is in no repository (personal skills) is fine."""
    path = Path(path).absolute()
    for part in (*reversed(path.parents), path):
        if not part.is_symlink():
            continue
        holder = next((c for c in part.parents if (c / ".git").exists()), None)
        # A dotfiles repository covering the whole home folder is not a project.
        if holder is not None and holder.resolve() != Path.home().resolve() and holder.resolve() not in (part.resolve(), *part.resolve().parents):
            return True
    return False


def is_working_tree_clean(repo_root: Path, path: Path) -> bool:
    """True only if `path` is tracked and unchanged. An untracked or ignored
    file has no commit to roll back to, and `git status` says nothing at all
    about an ignored one."""
    target = str(Path(path).resolve())
    tracked = subprocess.run(["git", "ls-files", "--error-unmatch", "--", target], cwd=repo_root, capture_output=True)
    if tracked.returncode != 0:
        return False
    result = subprocess.run(
        ["git", "status", "--porcelain", "--", target], cwd=repo_root, capture_output=True, text=True, check=True
    )
    return result.stdout.strip() == ""


def checkout_head(repo_root: Path, path: Path) -> None:
    """Restores `path` to its content at HEAD — the rollback mechanism
    plan.md §9 describes for Claude Code targets ("restore from the
    prior git commit"). Raises GitError if the restore itself fails
    (plan.md §6's `rollback_failed`), never retries silently."""
    result = subprocess.run(
        ["git", "checkout", "HEAD", "--", str(Path(path).resolve())],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise GitError(f"git checkout HEAD -- {path} failed: {result.stderr.strip()}")


def is_mid_merge_or_rebase(repo_root: Path) -> bool:
    """plan.md §4's GitHub-adapter row names this as a *separate* check
    from `is_working_tree_clean` — a mid-merge/mid-rebase state can show
    a clean `git status` for the specific file being read even while the
    repo as a whole is mid-operation, which `--porcelain` on one path
    wouldn't surface."""
    return (repo_root / ".git" / "MERGE_HEAD").exists() or (repo_root / ".git" / "rebase-merge").exists() or (
        repo_root / ".git" / "rebase-apply"
    ).exists()


def create_branch(repo_root: Path, branch_name: str) -> None:
    """plan.md §4: GitHub-adapter write-back "commit[s] on a branch,
    never on the tracked checkout directly."""
    result = subprocess.run(["git", "checkout", "-b", branch_name], cwd=repo_root, capture_output=True, text=True)
    if result.returncode != 0:
        raise GitError(f"git checkout -b {branch_name} failed: {result.stderr.strip()}")


def commit_paths(repo_root: Path, paths: list[Path], message: str) -> None:
    """Commits exactly `paths`. Never `git add -A`: the user's other work must
    not end up on a branch this tool pushes."""
    targets = [str(Path(p).resolve()) for p in paths]
    for command in (["git", "add", "--", *targets], ["git", "commit", "-q", "-m", message, "--", *targets]):
        result = subprocess.run(command, cwd=repo_root, capture_output=True, text=True)
        if result.returncode != 0:
            raise GitError(f"git {command[1]} failed: {(result.stderr or result.stdout).strip()}")


def branch_slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-")[:60] or "skill"


def commit_one_file(repo_root: Path, path: Path, message: str) -> bool:
    """Commits exactly `path` (even if ignored), leaving anything else the
    user has staged alone. False if there was nothing to commit or git refused."""
    if not subprocess.run(["git", "add", "-f", "--", str(path)], cwd=repo_root, capture_output=True).returncode == 0:
        return False
    result = subprocess.run(["git", "commit", "-q", "-m", message, "--", str(path)], cwd=repo_root, capture_output=True)
    return result.returncode == 0


def push_branch_best_effort(repo_root: Path, branch_name: str) -> bool:
    """Pushes using the user's own *already-authenticated* `git` — this
    tool never stores or requests git credentials itself (plan.md §9).
    Best-effort: a missing remote, no network, or no push access is a
    real, expected outcome for a local-only repo, not a hard failure —
    returns False rather than raising, so a caller can report it as a
    manual next step instead of aborting the whole delivery."""
    try:
        result = subprocess.run(
            ["git", "push", "-u", "origin", branch_name], cwd=repo_root, capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def checkout_branch(repo_root: Path, branch_name: str) -> None:
    """Switches to an *existing* branch — distinct from `create_branch`'s
    `checkout -b`. `pull_request` mode uses this to return the main
    working tree to its original branch right after committing the
    diff onto a side branch, so nothing about the tracked file on
    `base_branch` changes until an actual merge happens (plan.md §6:
    "Apply performs no file write of its own")."""
    result = subprocess.run(["git", "checkout", branch_name], cwd=repo_root, capture_output=True, text=True)
    if result.returncode != 0:
        raise GitError(f"git checkout {branch_name} failed: {result.stderr.strip()}")


def current_branch(repo_root: Path) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def is_in_checkout(repo_root: Path, commit: str) -> bool:
    result = subprocess.run(["git", "merge-base", "--is-ancestor", commit, "HEAD"], cwd=repo_root, capture_output=True)
    return result.returncode == 0


def head_commit(repo_root: Path) -> str:
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def current_position(repo_root: Path) -> str:
    """What to check out to get back here: the branch, or the commit if detached."""
    branch = current_branch(repo_root)
    if branch != "HEAD":
        return branch
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def merge_branch(repo_root: Path, branch_name: str, message: str) -> None:
    """A real `git merge --no-ff` — used by the *fake* PR gateway in
    tests to simulate "GitHub merged the PR" with an actual merge
    commit, and available to a real gateway's own post-merge-sync step
    if one is ever needed. Raises GitError on conflict or any other
    failure — callers never retry a merge conflict silently."""
    result = subprocess.run(
        ["git", "merge", "--no-ff", "-m", message, branch_name], cwd=repo_root, capture_output=True, text=True
    )
    if result.returncode != 0:
        raise GitError(f"git merge --no-ff {branch_name} failed: {result.stderr.strip()}")


def current_user_identity() -> str:
    """`git user.email`, falling back to the OS user — plan.md §6: an
    approval's `actor` is "auto-derived... at the moment the policy is
    written — never hand-typed, so it can't be set to an arbitrary
    string." Used the same way for who approved/rejected a change."""
    try:
        result = subprocess.run(
            ["git", "config", "user.email"], capture_output=True, text=True, check=True
        )
        email = result.stdout.strip()
        if email:
            return email
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass
    import getpass

    try:
        return getpass.getuser()
    except (KeyError, OSError):  # a container user with no entry in the password file
        return f"uid:{os.getuid()}"
