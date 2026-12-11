"""Settings must do what they say, and what a crash leaves behind must show."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import SKILL
from test_providers import scripted_model, stand_in  # noqa: F401
from test_safety import make_log
from skillimprover import cli
from skillimprover.adapters.skill_md import SkillMdAdapter
from skillimprover.config import ConfigLoader
from skillimprover.delivery import Deliverer
from skillimprover.locks import FileLock, LockWaitTimeout
from skillimprover.models import DeliveryTarget
from skillimprover.pipeline.deliver import InstallsTracker

# Invented values that only have the shape of the real thing.
FAKE_TOKEN = "gh" + "p_" + "A" * 36
FAKE_ADDRESS = "someone@example.com"


def feedback(repo, note):
    assert cli.main(["feedback", "add", "demo", note, "--project-root", str(repo)]) == 0
    return (repo / ".skillimprover" / "log.jsonl").read_text()


def test_feedback_notes_are_redacted_before_they_are_logged(repo, capsys):
    log = feedback(repo, f"it failed for {FAKE_ADDRESS} using {FAKE_TOKEN}")
    assert FAKE_TOKEN not in log and FAKE_ADDRESS not in log
    assert "it failed for [redacted] using [redacted]" in log


def test_redaction_can_be_turned_off(repo):
    (repo / ".skillimprover").mkdir()
    (repo / ".skillimprover" / "config.yaml").write_text("feedback: {redact_before_log: false}\n")
    assert FAKE_ADDRESS in feedback(repo, f"mail {FAKE_ADDRESS}")


def test_every_default_setting_is_read_somewhere():
    raw = ConfigLoader().load(Path("/nonexistent")).raw
    code = "\n".join(p.read_text() for p in Path(cli.__file__).parent.rglob("*.py"))
    leaves = [(s, k) for s, v in raw.items() if isinstance(v, dict) for k in v]
    assert [f"{s}.{k}" for s, k in leaves if f'"{k}"' not in code and f"'{k}'" not in code] == []
    for gone in ("allow_script_execution", "sandbox", "schedule", "scope"):
        assert gone not in {k for _s, k in leaves}
    assert "enabled" not in raw["feedback"]


def test_an_edit_whose_check_never_finished_is_reported(repo, capsys):
    log = cli._build_audit_log(ConfigLoader().load(repo), repo)
    entry = {"change_id": "chg_x", "skill": "demo", "ts": "2026-01-01T00:00:00+00:00"}
    log.append({**entry, "state": "applied", "apply_phase": "pending"})
    log.append({**entry, "state": "applied", "apply_phase": "confirmed"})
    cli.main(["status", "--project-root", str(repo)])
    assert "apply_unchecked: change_id=chg_x" in capsys.readouterr().out
    log.append({**entry, "state": "post_apply_check", "result": "passed"})
    cli.main(["status", "--project-root", str(repo)])
    assert "apply_unchecked" not in capsys.readouterr().out


def test_a_lock_left_by_a_killed_process_does_not_block(tmp_path):
    path = tmp_path / "a.lock"
    holder = "import os, signal; from skillimprover.locks import FileLock; " \
             f"FileLock({str(path)!r}, timeout_seconds=1).acquire(); os.kill(os.getpid(), signal.SIGKILL)"
    env = {**os.environ, "PYTHONPATH": str(Path(cli.__file__).parent.parent)}
    subprocess.run([sys.executable, "-c", holder], env=env, check=False)
    assert path.exists()
    with FileLock(path, timeout_seconds=0.5):
        pass
    assert not path.exists()


def test_a_live_lock_still_excludes(tmp_path):
    with FileLock(tmp_path / "a.lock", timeout_seconds=1):
        with pytest.raises(LockWaitTimeout):
            FileLock(tmp_path / "a.lock", timeout_seconds=0.2).acquire()


class FakeSkillsApi:
    def __init__(self):
        self.created, self.deleted = 0, []
        outer = self

        class Versions:
            def create(self, **_kw):
                return type("V", (), {"version": "v2"})

            def delete(self, version, **_kw):
                outer.deleted.append(version)

        self.versions = Versions()

    def create(self, **_kw):
        self.created += 1
        return type("S", (), {"id": "skill_1"})


def test_rolling_back_an_api_update_keeps_the_skill_id(repo):
    api = FakeSkillsApi()
    installs = InstallsTracker(repo / ".skillimprover" / "installs.json", make_log(repo))
    deliverer = Deliverer(repo, None, installs, SkillMdAdapter(), [], api_client=lambda: api)
    target = [DeliveryTarget.CLAUDE_API]
    old = SkillMdAdapter().read(repo / "demo")
    deliverer.deliver(old, target)
    (repo / "demo" / "SKILL.md").write_text(SKILL.replace("old tool", "new tool"))
    new = SkillMdAdapter().read(repo / "demo")
    deliverer.deliver(new, target)
    (repo / "demo" / "SKILL.md").write_text(SKILL)
    deliverer.rollback_targets(old, target, version=new.content_hash)
    assert api.deleted == ["v2"]
    deliverer.deliver(old, target)
    assert api.created == 1
    assert json.loads((repo / ".skillimprover" / "installs.json").read_text())["demo"]["claude_api"]["skill_api_id"] == "skill_1"
