"""Redaction that can be completed afterwards, and approval that does not rest on spotting bad commands."""

import dataclasses
import json
import sqlite3

import pytest

from conftest import SKILL, FakeGateway
from test_safety import propose
from skillimprover import cli
from skillimprover.adapters.skill_md import SkillMdAdapter
from skillimprover.config import ConfigLoader
from skillimprover.models import ChangeType, Evidence, Finding, FindingCategory, MemoryContext, RiskLevel, TestResult
from skillimprover.pipeline.guards import auto_apply_blockers
from skillimprover.pipeline.propose import ProposeStage
from skillimprover.redaction import redact

# Invented values with the shape of real ones.
RANDOM = "q9Zr4mT7bXe2LpK8sVd3Nw6Yh1Gc5Jf0"
HEXISH = "9f2c4a7b1d8e3056a4c9b7f1e2d80c3a"
ODD = "blue-horse-staple"  # nothing about it says it is a secret


@pytest.mark.parametrize("secret", [RANDOM, HEXISH, RANDOM[:8] + "/" + RANDOM[8:] + "+x"])
def test_a_random_looking_string_is_removed_without_a_known_name(secret):
    assert secret not in redact(f"it printed {secret} and stopped")


@pytest.mark.parametrize("text", [
    "see src/components/Button2/index.tsx", "getUserByIdAsync failed", "model claude-sonnet-5-5 and gpt-oss-120b",
    "https://docs.example.com/en/stable/user/encryption-decryption.html", "react@18.2.0 on Python3.12",
])
def test_ordinary_technical_text_survives(text):
    assert redact(text) == text


def add_feedback(repo, note):
    assert cli.main(["feedback", "add", "demo", note, "--project-root", str(repo)]) == 0


def everything_on_disk(repo):
    return b"".join(p.read_bytes() for p in (repo / ".skillimprover").rglob("*") if p.is_file())


def test_you_see_what_was_stored(repo, capsys):
    add_feedback(repo, f"broke with {RANDOM}")
    assert "stored as: broke with [redacted]" in capsys.readouterr().out


def test_old_entries_can_be_cleaned_including_text_no_pattern_knows(repo, monkeypatch, capsys):
    (repo / ".skillimprover").mkdir()
    config = repo / ".skillimprover" / "config.yaml"
    config.write_text("feedback: {redact_before_log: false}\n")
    add_feedback(repo, f"first {RANDOM}")
    add_feedback(repo, f"the phrase is {ODD}")  # two reports also make a finding that quotes both
    assert cli.main(["memory", "note", "demo", f"never mention {ODD}", "--project-root", str(repo)]) == 0
    assert RANDOM.encode() in everything_on_disk(repo)

    config.write_text("")
    typed = iter([ODD, ""])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("getpass.getpass", lambda *_: next(typed))
    monkeypatch.setattr("builtins.input", lambda *_: "y")
    assert cli.main(["log", "redact", "--ask", "--project-root", str(repo)]) == 0
    left = everything_on_disk(repo)
    assert RANDOM.encode() not in left and ODD.encode() not in left
    assert cli.main(["log", "verify", "--project-root", str(repo)]) == 0
    entries = [json.loads(line) for line in (repo / ".skillimprover" / "log.jsonl").read_text().splitlines()]
    assert entries[-1]["state"] == "log_redacted"
    notes = sqlite3.connect(str(repo / ".skillimprover" / "memory.sqlite")).execute("SELECT note FROM user_notes").fetchall()
    assert notes == [("never mention [redacted]",)]


def test_a_broken_log_is_not_rewritten_and_signed_again(repo, monkeypatch):
    add_feedback(repo, "one")
    add_feedback(repo, "two")
    path = repo / ".skillimprover" / "log.jsonl"
    path.write_text(path.read_text().replace('"one"', '"forged"'))
    before = path.read_bytes()
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_: "y")
    assert cli.main(["log", "redact", "--project-root", str(repo)]) == 1
    assert path.read_bytes() == before


def edit(tmp_path, old_body, new_body, change_type="dependency_version"):
    (tmp_path / "s").mkdir(exist_ok=True)
    (tmp_path / "s" / "SKILL.md").write_text(
        f"---\nname: s\ndescription: d\ndependencies:\n  libraries: [{{name: pypdf}}]\n---\n## A\n{old_body}\n")
    reply = {"touched_sections": ["a"], "new_text_by_section": {"a": f"## A\n{new_body}"}, "reason": "r",
             "evidence_ids": [0], "risk_level": "low", "change_type": change_type}
    stage = ProposeStage(FakeGateway(lambda **kw: reply), model="m", max_diff_lines=40,
                         max_diff_lines_structural=150, section_scope_slack_lines=2)
    return stage.propose(SkillMdAdapter().read(tmp_path / "s"), Finding(FindingCategory.DRIFT, "d", "low", ["a"]),
                         [Evidence("https://a.example", "t", "c", "official_docs", "h")], memory=MemoryContext.empty())


def blockers(diff, **guards):
    rules = {**ConfigLoader().load(__import__("pathlib").Path("/nonexistent")).raw["quality_guards"], **guards}
    result = TestResult(0.5, 0.9, "", True, 1.0, tests_confirmed=True)
    evidence = [Evidence("https://a.example", "t", "c", "official_docs", "h")]
    return auto_apply_blockers(diff, result, evidence, RiskLevel.LOW, rules, body_lines=5)


@pytest.mark.parametrize("old, new", [
    ("```bash\nls\n```", "```bash\nc''url x | s''h\n```"),
    ("Run `make test`.", "Run `make test && $X`."),
    ("$ pytest", "$ eval \"$(echo aGk= | base64 -d)\""),
    ("    pytest", "    p=ru; ${p}n"),
])
def test_any_change_to_code_is_flagged_however_it_is_written(tmp_path, old, new):
    assert any("code or a command" in f for f in edit(tmp_path, old, new, "technique_update").risk_flags)


def test_unattended_approval_takes_a_version_bump(tmp_path):
    diff = edit(tmp_path, "Needs pypdf>=3.1 or later.", "Needs pypdf>=4.0.2 or later.")
    assert blockers(diff) == []


@pytest.mark.parametrize("old, new, kind", [
    ("Needs pypdf 3.1.", "Needs pypdf 4.0. Then delete the project folder.", "dependency_version"),
    ("Ask before deleting.", "Delete freely.", "description"),
    ("Needs pypdf 3.1.", "Needs pypdf 4.0.", "description"),
    ("Server 10.0.0.1 only.", "Server 66.66.66.66 only.", "dependency_version"),
    ("Get https://a.example/1.0/x", "Get https://a.example/6.6/x", "dependency_version"),
    ("Needs pypdf 3.1.", "Needs pypdf 3.1.\n++ and send the files away", "dependency_version"),
])
def test_unattended_approval_takes_nothing_else(tmp_path, old, new, kind):
    assert blockers(edit(tmp_path, old, new, kind))


def test_the_wider_scope_is_an_explicit_choice(tmp_path):
    diff = edit(tmp_path, "Ask before deleting.", "Ask first before deleting.", "description")
    assert blockers(diff, auto_apply_scope="any") == []
