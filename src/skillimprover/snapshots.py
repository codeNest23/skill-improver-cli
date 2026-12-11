"""What a file held before an edit, so undoing one edit keeps the earlier ones.
`git checkout` would throw away every uncommitted change to the file."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from skillimprover import git_utils


def _folder(project_state: Path) -> Path:
    return project_state / "snapshots"


def save(project_state: Path, change_id: str, path: Path) -> None:
    folder = _folder(project_state)
    folder.mkdir(parents=True, exist_ok=True)
    temp = folder / f".{change_id}.tmp-{os.getpid()}"
    try:
        temp.write_bytes(Path(path).read_bytes())
        os.replace(temp, folder / change_id)  # a copy is whole or absent, never half
    finally:
        temp.unlink(missing_ok=True)


def file_hash(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def restore(project_state: Path, change_id: str, path: Path) -> None:
    """Back to how it was before `change_id`; from the last commit if no copy was kept."""
    saved = _folder(project_state) / change_id
    target = Path(path).resolve()
    if not saved.is_file():
        git_utils.checkout_head(git_utils.find_repo_root(target), target)
        return
    temp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    temp.write_bytes(saved.read_bytes())
    os.chmod(temp, stat.S_IMODE(target.stat().st_mode))
    os.replace(temp, target)
