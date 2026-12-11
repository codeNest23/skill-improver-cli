"""Defects found reviewing the settings and pull request fixes."""

import dataclasses
import errno
import os

import pytest

from conftest import git
from test_hunt import Hosted, flow, read
from test_safety import propose
from skillimprover import cli
from skillimprover.adapters.dispatch import FormatDispatcher
from skillimprover.config import ConfigLoader
from skillimprover.locks import FileLock
from skillimprover.models import PullRequestState
from skillimprover.pipeline.feedback import redact
from skillimprover.state_machine import ChangeState


def test_a_merge_that_is_not_in_this_checkout_is_not_confirmed(repo):
    host = Hosted()
    skill = read(repo)
    flow(repo, host).run(skill, propose(skill, "steps", "## Steps\nNew.\n"), None, "chg_a", FormatDispatcher())
    flow(repo, host).run(skill, propose(skill, "notes", "## Notes\nBe very careful.\n"), None, "chg_b", FormatDispatcher())
    git(repo, "merge", "-q", "--no-edit", host.opened[0])  # only the first reaches this checkout
    host.state = PullRequestState.MERGED
    states = [outcome.state for _shape, outcome in flow(repo, host).settle(read(repo))]
    assert states == [ChangeState.POST_APPLY_CHECK, ChangeState.AWAITING_APPROVAL]


def test_a_squash_merge_is_confirmed_by_its_merge_commit(repo):
    class Squashed(Hosted):
        merge_sha = None

        def get_status(self, repo_root, pr):
            return dataclasses.replace(super().get_status(repo_root, pr), merge_sha=self.merge_sha)

    host = Squashed()
    skill = read(repo)
    flow(repo, host).run(skill, propose(skill, "steps", "## Steps\nNew.\n"), None, "chg_a", FormatDispatcher())
    git(repo, "merge", "-q", "--squash", host.opened[0])
    git(repo, "commit", "-qm", "squashed")
    path = repo / "demo" / "SKILL.md"
    path.write_text(path.read_text() + "later\n")
    git(repo, "commit", "-qam", "later")
    host.merge_sha = git(repo, "rev-parse", "HEAD~1").strip()
    host.state = PullRequestState.MERGED
    [(_shape, outcome)] = flow(repo, host).settle(read(repo))
    assert outcome.state is ChangeState.POST_APPLY_CHECK


@pytest.mark.parametrize("code", [errno.EEXIST, errno.EINVAL, errno.ENOENT])
def test_a_lock_folder_vanishing_underneath_is_retried(tmp_path, monkeypatch, code):
    real, failures = os.open, [code]

    def flaky(path, *args, **kwargs):
        if str(path).endswith(".lock") and failures:
            raise OSError(failures.pop(), "raced")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", flaky)
    with FileLock(tmp_path / "locks" / "a.lock", timeout_seconds=2):
        pass
    assert not failures


# Invented values in the shapes the reviewer tried.
BODY = "b3BlbnNzaC1rZXktdjE" * 3
BLOCK = "-----BEGIN OPENSSH " + "PRIVATE KEY-----\n" + BODY + "\n-----END OPENSSH " + "PRIVATE KEY-----"


@pytest.mark.parametrize("text, hidden", [
    (f"see {BLOCK} there", BODY),
    ("pass" + "word=Sup3rValue12345", "Sup3rValue12345"),
    ("pass" + 'word: "hunter2x"', "hunter2x"),
    ("Authorization: Bearer abc123def456ghi789", "abc123def456ghi789"),
    ("used github_" + "pat_" + "11ABCDEFG0123456789_abcdef", "11ABCDEFG0123456789"),
])
def test_more_shapes_are_redacted(text, hidden):
    assert hidden not in redact(text)


def test_package_versions_and_ordinary_words_survive():
    text = "breaks with react@18.2.0 and pypdf@4.0.1, ok on @types/node@20.1.0; the token limit is wrong"
    assert redact(text) == text


def test_keeping_the_edit_clears_the_warning(repo, capsys):
    log = cli._build_audit_log(ConfigLoader().load(repo), repo)
    path = repo / "demo" / "SKILL.md"
    path.write_text(path.read_text() + "unchecked edit\n")
    entry = {"change_id": "chg_x", "skill": "demo", "ts": "2026-01-01T00:00:00+00:00", "path": str(path)}
    log.append({**entry, "state": "applied", "apply_phase": "confirmed"})
    cli.main(["status", "--project-root", str(repo)])
    assert "apply_unchecked" in capsys.readouterr().out
    git(repo, "commit", "-qam", "kept it")
    cli.main(["status", "--project-root", str(repo)])
    assert "apply_unchecked" not in capsys.readouterr().out


@pytest.mark.parametrize("name", ["AWS_SECRET_ACCESS_KEY", "client_secret", "DB_PASSWORD", "refreshToken"])
def test_longer_variable_names_are_redacted(name):
    assert "abcdef123456XYZ" not in redact(f"export {name}=abcdef123456XYZ")


def test_prose_and_prerelease_pins_survive():
    text = "the token: field is missing; secret: the skill forgot; next@14.0.0-canary.rc broke"
    assert redact(text) == text


def test_the_warning_goes_when_the_file_is_gone_and_stays_gone(repo, capsys):
    from skillimprover.adapters.skill_md import SkillMdAdapter

    log = cli._build_audit_log(ConfigLoader().load(repo), repo)
    path = repo / "demo" / "SKILL.md"
    path.write_text(path.read_text() + "unchecked edit\n")
    entry = {"change_id": "chg_x", "skill": "demo", "ts": "2026-01-01T00:00:00+00:00", "path": str(path),
             "version_after": SkillMdAdapter().read(path).content_hash}
    log.append({**entry, "state": "applied", "apply_phase": "confirmed"})

    def warned():
        cli.main(["status", "--project-root", str(repo)])
        return "apply_unchecked" in capsys.readouterr().out

    assert warned()
    git(repo, "commit", "-qam", "kept it")
    path.write_text(path.read_text() + "unrelated work\n")
    assert not warned()
    git(repo, "rm", "-qf", "demo/SKILL.md")
    git(repo, "commit", "-qm", "removed")
    assert not warned()
