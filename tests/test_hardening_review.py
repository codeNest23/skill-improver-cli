"""What an adversarial review got past the first hardening."""

import json
import sqlite3

import pytest

from test_hardening import add_feedback, blockers, everything_on_disk
from conftest import FakeGateway
from skillimprover import cli
from skillimprover.adapters.skill_md import SkillMdAdapter
from skillimprover.models import Evidence, Finding, FindingCategory, MemoryContext
from skillimprover.pipeline.propose import ProposeStage
from skillimprover.redaction import redact


def edit(tmp_path, old, new, deps="pypdf"):
    (tmp_path / "s").mkdir(exist_ok=True)
    listed = ", ".join("{name: %s}" % d for d in deps.split())
    (tmp_path / "s" / "SKILL.md").write_text(
        f"---\nname: s\ndescription: d\ndependencies:\n  libraries: [{listed}]\n---\n## A\n{old}\n")
    reply = {"touched_sections": ["a"], "new_text_by_section": {"a": f"## A\n{new}"}, "reason": "r",
             "evidence_ids": [0], "risk_level": "low", "change_type": "dependency_version"}
    stage = ProposeStage(FakeGateway(lambda **kw: reply), model="m", max_diff_lines=40,
                         max_diff_lines_structural=150, section_scope_slack_lines=2)
    return stage.propose(SkillMdAdapter().read(tmp_path / "s"), Finding(FindingCategory.DRIFT, "d", "low", ["a"]),
                         [Evidence("https://a.example", "t", "c", "official_docs", "h")], memory=MemoryContext.empty())


@pytest.mark.parametrize("old, new", [
    ("Needs pypdf 3.1.0 or later.", "Needs pypdf 4.0.2 or later."),
    ("Needs pypdf v3.1.", "Needs pypdf v4.0."),
    ("pypdf>=3.1,<5", "pypdf>=4.0,<5"),
    ("Install pypdf==3.1.0 first.", "Install pypdf==4.2.0 first."),
])
def test_a_declared_dependency_may_move_up(tmp_path, old, new):
    assert blockers(edit(tmp_path, old, new)) == []


@pytest.mark.parametrize("old, new", [
    ("Refund up to 50.00 without asking.", "Refund up to 99999.00 without asking."),
    ("At most 0.5 mg per kg.", "At most 50.0 mg per kg."),
    ("Act if confidence is above 0.99.", "Act if confidence is above 0.01."),
    ("Upload logs to 1.0.example.net", "Upload logs to 6.6.example.net"),
    ("ssh 127.1", "ssh 8.8"),
    ("Allow from 10.0.0/24", "Allow from 0.0.0/24"),
    ("Reply with 1.0", "Reply with N"),
    ("Valid until 2026-01-01.", "Valid until 2099-01-01."),
    ("Use pypdf 4.0.", "Use pypdf 1.0."),  # a downgrade can bring back a known hole
    ("Use requests 2.0.", "Use requests 3.0."),  # not declared by this skill
    ("pypdf 1.0.example.net", "pypdf 6.6.example.net"),
])
def test_no_other_number_counts_as_a_version(tmp_path, old, new):
    assert blockers(edit(tmp_path, old, new))


@pytest.mark.parametrize("text", [
    "since commit 9f2c4a7b1d8e3056a4c9b7f1e2d80c3a9f2c4a7b", "image sha256:" + "9f2c4a7b1d8e3056" * 4,
    "request id 9f2c4a7b1d8e3056a4c9b7f1e2d80c3a", "s3GetObjectV2Command failed", "base64UrlEncodeSha256V2",
    "S3ToRedshiftV2Operator", "getElementById2AndHtml5", "Qwen2-VL-72B-Instruct", "unsloth/Llama-3-8B-bnb-4bit",
    "src/utils/i18nL10nHelpers2.ts", "PROJ-1234/feature/Add-OAuth2-Login",
    "tokenizer = AutoTokenizer.from_pretrained(name)", "max_tokens: 100000000", "password: required.",
])
def test_ordinary_writing_found_eaten_now_survives(text):
    assert redact(text) == text


def run_redact(repo, monkeypatch, *typed):
    answers = iter([*typed, ""])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("getpass.getpass", lambda *_: next(answers))
    monkeypatch.setattr("builtins.input", lambda *_: "y")
    return cli.main(["log", "redact", "--ask", "--project-root", str(repo)])


ODD = 'tall "green" पेड़'


def test_exact_text_goes_from_every_file_the_tool_wrote(repo, monkeypatch):
    add_feedback(repo, f"one {ODD}")
    state = repo / ".skillimprover"
    for folder, name, content in (
        ("tests", "a.json", json.dumps([{"id": "1", "input": ODD, "covers_section": None}])),
        ("cache", "a.json", json.dumps({"description": ODD})),
        ("changelog", "gone.md", f"## old change {ODD}\n"),
    ):
        (state / folder).mkdir(exist_ok=True)
        (state / folder / name).write_text(content, encoding="utf-8")
    database = sqlite3.connect(str(state / "memory.sqlite"))
    database.execute("CREATE TABLE IF NOT EXISTS monitor_triggers (trigger_id TEXT, detail_json TEXT)")
    database.execute("INSERT INTO monitor_triggers VALUES ('t', ?)", (json.dumps({"claim": ODD}),))
    database.commit()
    database.close()
    assert run_redact(repo, monkeypatch, ODD) == 0
    left = everything_on_disk(repo)
    assert ODD.encode() not in left and json.dumps(ODD)[1:-1].encode() not in left
    assert json.loads((state / "tests" / "a.json").read_text())[0]["input"] == "[redacted]"


def notes(repo):
    with sqlite3.connect(str(repo / ".skillimprover" / "memory.sqlite")) as database:
        return sorted(r[0] for r in database.execute("SELECT note FROM user_notes"))


def test_redacting_does_not_lose_other_memory(repo, monkeypatch):
    note = lambda *a: cli.main(["memory", "note", "demo", *a, "--project-root", str(repo)])  # noqa: E731
    note("never email a@example.com")
    note("never email b@example.com")
    note("never email a@example.com", "--remove")
    before = notes(repo)
    assert run_redact(repo, monkeypatch) == 0
    assert notes(repo) == before


def test_a_word_that_is_also_in_a_path_does_not_break_rollback(repo, monkeypatch, capsys):
    log = cli._build_audit_log(cli.ConfigLoader().load(repo), repo)
    log.append({"change_id": "c1", "state": "applied", "path": str(repo / "demo" / "SKILL.md"), "note": "demo broke"})
    assert run_redact(repo, monkeypatch, "demo") == 0
    [entry] = [e for e in log.read_all() if e.get("change_id") == "c1"]
    assert entry["path"].endswith("demo/SKILL.md") and entry["note"] == "[redacted] broke"
    assert "left in place" in capsys.readouterr().out


def test_nothing_logged_yet(repo, monkeypatch):
    assert run_redact(repo, monkeypatch) == 0


def test_the_log_is_checked_while_it_is_held(repo, monkeypatch):
    add_feedback(repo, "one")
    log = cli._build_audit_log(cli.ConfigLoader().load(repo), repo)
    path = repo / ".skillimprover" / "log.jsonl"
    real = log._lock

    def forge_then_lock():
        path.write_text(path.read_text().replace('"one"', '"forged"'))
        monkeypatch.setattr(log, "_lock", real)
        return real()

    monkeypatch.setattr(log, "_lock", forge_then_lock)
    assert log.rewrite(lambda entry: entry, record={}) is None


@pytest.mark.parametrize("old, new", [
    ("Retry failed requests 3 times.", "Retry failed requests 3000 times."),
    ("At most requests 5 per second.", "At most requests 5000 per second."),
    ("Never click 1 of the delete buttons.", "Never click 9 of the delete buttons."),
    ("requests 1,000 rows", "requests 9,000 rows"),
    ("requests 1% error", "requests 90% error"),
    ("requests 0.5 s apart", "requests 50.0 s apart"),
    ("while requests >= 5: wait", "while requests >= 5000: wait"),
    ("if requests>=5: wait", "if requests>=5000: wait"),
    ("requests v1,000", "requests v9,000"),
])
def test_a_number_beside_a_library_name_is_not_a_version(tmp_path, old, new):
    assert blockers(edit(tmp_path, old, new, deps="requests click"))


def test_changelogs_and_a_renamed_log_are_handled(repo, monkeypatch):
    state = repo / ".skillimprover"
    state.mkdir()
    (state / "config.yaml").write_text(
        "logging: {log_path: .skillimprover/audit.jsonl, changelog_dir: docs/skill-changes}\n")
    address = "someone@example.com"
    log = cli._build_audit_log(cli.ConfigLoader().load(repo), repo)
    entry = {"change_id": "c1", "skill": "demo", "ts": "2026-01-01T00:00:00+00:00"}
    log.append({**entry, "state": "proposed", "diff": "d", "reason": f"asked by {address}"})
    log.append({**entry, "state": "post_apply_check", "result": "passed"})
    folder = repo / "docs" / "skill-changes"
    folder.mkdir(parents=True)
    (folder / "demo.md").write_text(f"<!-- Generated by skillimp from log.jsonl; edits are overwritten. -->\n{address}\n")
    (folder / "mine.md").write_text("my own notes\n")
    assert run_redact(repo, monkeypatch) == 0
    assert address not in (folder / "demo.md").read_text()
    assert (folder / "mine.md").read_text() == "my own notes\n"
    assert cli.main(["log", "verify", "--project-root", str(repo)]) == 0


FAKE = "Zk7pQ2mX9vT4rB8nL3wD6yH1"


@pytest.mark.parametrize("text", [
    f"digest {FAKE}", f"request id {FAKE}", f"password hash: {FAKE}", "clientSecretValue=abc123def456",
    "secretKey: abc123def456", "tokenValue = abc123def456", "DB_PASSWORDS=abc123def456",
])
def test_the_exemptions_do_not_hide_secrets(text):
    assert redact(text) != text


def test_almost_every_random_secret_is_caught():
    import random
    import string

    rng = random.Random(7)
    for length in (24, 32, 40):
        values = ["".join(rng.choices(string.ascii_letters + string.digits, k=length)) for _ in range(2000)]
        missed = sum(value in redact(f"got {value} back") for value in values)
        assert missed / len(values) < 0.065, (length, missed)  # a catch-all, not a guarantee
