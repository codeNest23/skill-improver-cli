import subprocess
from pathlib import Path

import pytest

from skillimprover.gateway import ModelGateway


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """The signing key and personal skills never touch the real home."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("HOME", str(home))  # "~" in config is expanded from this, not from Path.home
    for name in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(name, "t")
    for name in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(name, "t@example.com")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    for name in ("SKILLIMP_PROVIDER", "SKILLIMP_MODEL", "SKILLIMP_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    return home


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


SKILL = """---
name: demo
description: Reads PDFs
---
## Steps
Use the old tool.

## Notes
Be careful.
"""


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "project"
    (root / "demo").mkdir(parents=True)
    (root / "demo" / "SKILL.md").write_text(SKILL, encoding="utf-8")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    return root


class FakeGateway(ModelGateway):
    def __init__(self, structured=None, text="answer"):
        self.structured = structured or (lambda **kw: {})
        self.text = text
        self.calls = []

    def complete_structured(self, **kw):
        self.calls.append(kw)
        return self.structured(**kw)

    def complete_text(self, **kw):
        self.calls.append(kw)
        return self.text(**kw) if callable(self.text) else self.text
