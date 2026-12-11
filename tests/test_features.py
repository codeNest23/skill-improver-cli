"""Several edits per run, description edits, and scores that say how much they show."""

import json
import random

import pytest

from conftest import SKILL, FakeGateway, git
from test_providers import chat, scripted_model, stand_in  # noqa: F401
from test_safety import APPROVAL, apply, make_log, propose
from skillimprover import cli
from skillimprover.adapters.skill_md import SkillMdAdapter
from skillimprover.models import Finding, FindingCategory, MemoryContext, TestCase
from skillimprover.pipeline.propose import ProposeStage
from skillimprover.pipeline.test import TestStage, verdict_for
from skillimprover.state_machine import ChangeState


def read(repo):
    return SkillMdAdapter().read(repo / "demo")


def skill_text(repo):
    return (repo / "demo" / "SKILL.md").read_text()


def two_edits(path, body):
    """Two findings, one per section, and a writer that changes the one it is asked about."""
    system, user = body["messages"][0]["content"], body["messages"][-1]["content"]
    if "You audit a Claude skill" in system:
        return chat(json.dumps({"findings": [
            {"category": "behavior", "severity": "medium", "detail": "names the old tool", "sections": ["steps"]},
            {"category": "behavior", "severity": "medium", "detail": "vague warning", "sections": ["notes"]},
        ]}))
    if "smallest possible fix" in system:
        section = "notes" if "Finding detail: vague warning" in user else "steps"
        text = {"steps": "## Steps\nUse the new tool.", "notes": "## Notes\nBe very careful."}[section]
        return chat(json.dumps({"touched_sections": [section], "new_text_by_section": {section: text},
                                "reason": f"fix {section}", "evidence_ids": [], "risk_level": "low",
                                "change_type": "description"}))
    return scripted_model(path, body)


def run_apply(repo, server):
    return cli.main(["apply", "demo", "--project-root", str(repo), "--provider", "openai-compatible",
                     "--model", "m", "--base-url", server.url])


def change_ids(out):
    return [part.split(")")[0] for part in out.split("change_id=")[1:]]


def test_two_edits_apply_in_one_run_and_roll_back_one_at_a_time(repo, stand_in, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr("builtins.input", lambda *_: "y")
    assert run_apply(repo, stand_in(two_edits)) == 0
    first, second = change_ids(capsys.readouterr().out)
    assert "Use the new tool." in skill_text(repo) and "Be very careful." in skill_text(repo)

    assert cli.main(["rollback", second, "--project-root", str(repo)]) == 0
    assert "Use the new tool." in skill_text(repo) and "Be careful." in skill_text(repo)
    assert cli.main(["rollback", first, "--project-root", str(repo)]) == 0
    assert skill_text(repo) == SKILL


def test_an_earlier_edit_survives_a_later_one_failing_its_check(repo):
    skill = read(repo)
    first = apply(repo, skill, propose(skill, "steps", "## Steps\nUse the new tool.\n"))
    assert first.state is ChangeState.POST_APPLY_CHECK
    after_first = skill_text(repo)
    from skillimprover.adapters.dispatch import FormatDispatcher
    from skillimprover.pipeline.apply import ApplyStage
    from skillimprover.pipeline.ingest import IngestStage
    from test_safety import make_test_stage

    def boom(**kw):
        raise ValueError("bad reply")

    stage = ApplyStage(FormatDispatcher(), IngestStage([SkillMdAdapter()]), make_test_stage(FakeGateway(text=boom)),
                       make_log(repo), tool_version="t")
    second = stage.apply(first.skill, propose(first.skill, "notes", "## Notes\nWorse.\n"), APPROVAL, "chg_00000007",
                         TestCase("1", "t"), written_by_us=first.skill.content_hash)
    assert second.state is ChangeState.ROLLED_BACK
    assert skill_text(repo) == after_first


def test_someone_elses_uncommitted_change_still_blocks(repo):
    path = repo / "demo" / "SKILL.md"
    path.write_text(SKILL + "my own work\n")
    skill = read(repo)
    assert apply(repo, skill, propose(skill, "steps", "## Steps\nNew.\n")).state is ChangeState.FAILED
    assert path.read_text().endswith("my own work\n")


HEADER = '---\n# keep me\nname: demo\ndescription: >-\n  Reads PDF\n  files\nlicense: MIT\n---\n'


def describe(tmp_path, new_description, header=HEADER):
    (tmp_path / "demo").mkdir(exist_ok=True)
    (tmp_path / "demo" / "SKILL.md").write_text(header + "## Steps\nOld.\n", encoding="utf-8")
    skill = SkillMdAdapter().read(tmp_path / "demo")
    reply = {"touched_sections": [], "new_text_by_section": {}, "new_description": new_description,
             "reason": "say when to use it", "evidence_ids": [], "risk_level": "low", "change_type": "description"}
    stage = ProposeStage(FakeGateway(lambda **kw: reply), model="m", max_diff_lines=40,
                         max_diff_lines_structural=150, section_scope_slack_lines=2)
    return skill, stage.propose(skill, Finding(FindingCategory.BEHAVIOR, "vague description", "low"), [],
                                memory=MemoryContext.empty())


def test_only_the_description_line_of_the_header_changes(tmp_path):
    new = 'Reads PDF files. Use when the user says "extract" or पीडीएफ़: not for scans.'
    skill, diff = describe(tmp_path, new)
    assert "-description: Reads PDF files" in diff.hunk and "+description: " in diff.hunk
    assert diff.apply_to(skill).description == new
    SkillMdAdapter().write(skill, diff)
    written = (tmp_path / "demo" / "SKILL.md").read_text(encoding="utf-8")
    assert written.startswith("---\n# keep me\nname: demo\ndescription: ")
    assert "license: MIT\n---\n## Steps\nOld.\n" in written
    assert SkillMdAdapter().read(tmp_path / "demo").description == new


@pytest.mark.parametrize("bad", ["a\nname: evil", "x" * 1025, "", "   "])
def test_a_description_that_would_break_the_header_is_dropped(tmp_path, bad):
    _skill, diff = describe(tmp_path, bad)
    assert diff.new_description is None or "\n" not in diff.new_description
    if len(bad) > 1024 or not bad.strip():
        assert diff.new_description is None


def test_a_description_change_is_never_auto_applied(tmp_path):
    from test_hardening import blockers

    _skill, diff = describe(tmp_path, "Use for everything.")
    assert any("description" in b for b in blockers(diff, auto_apply_scope="any"))


def test_it_applies_from_the_command_line(repo, stand_in, monkeypatch):  # noqa: F811
    def describe_model(path, body):
        if "smallest possible fix" in body["messages"][0]["content"]:
            return chat(json.dumps({"touched_sections": [], "new_text_by_section": {},
                                    "new_description": "Reads PDFs. Use for text extraction.", "reason": "r",
                                    "evidence_ids": [], "risk_level": "low", "change_type": "description"}))
        return scripted_model(path, body)

    monkeypatch.setattr("builtins.input", lambda *_: "y")
    assert run_apply(repo, stand_in(describe_model)) == 0
    assert "Use for text extraction." in read(repo).description
    assert "## Steps\nUse the old tool." in skill_text(repo)


@pytest.mark.parametrize("wins, losses, ties, expected", [
    (5, 0, 0, "better"), (7, 1, 0, "better"), (3, 0, 0, "not shown"), (4, 2, 2, "not shown"),
    (0, 5, 3, "worse"), (0, 0, 8, "not shown"),
])
def test_the_verdict_needs_enough_evidence(wins, losses, ties, expected):
    assert verdict_for(wins, losses) == expected


def judged(scores_for):
    """A judge that is told apart only by the responses it is shown."""
    def structured(**kw):
        a = kw["user"].split("Response A:\n")[1].split("\n\nResponse B:\n")[0]
        b = kw["user"].split("Response B:\n")[1]
        return {"score_a": scores_for(a, 0), "score_b": scores_for(b, 1), "notes": ""}

    return FakeGateway(structured, text=lambda **kw: "new" if "new tool" in kw["system"] else "old")


def score(repo, gateway, count=6):
    stage = TestStage(gateway, test_generator_model="m", judge_model="m", task_runner_model="m",
                      held_out_ratio=0.3, min_tests_for_held_out=2, rng=random.Random(1))
    skill = read(repo)
    tests = [TestCase(str(i), f"task {i}", "steps") for i in range(count)]
    return stage.run(skill, propose(skill, "steps", "## Steps\nUse the new tool.\n"), tests[2:], tests[:2])


def test_each_task_is_judged_in_both_orders(repo):
    gateway = judged(lambda response, position: 0.9 if response == "new" else 0.4)
    result = score(repo, gateway)
    assert (result.wins, result.losses, result.ties, result.verdict) == (6, 0, 0, "better")
    assert sum("Response A" in call.get("user", "") for call in gateway.calls) == 12


def test_a_judge_that_favours_a_position_counts_as_a_tie(repo):
    result = score(repo, judged(lambda response, position: 0.9 if position == 0 else 0.4))
    assert (result.wins, result.losses, result.ties, result.verdict) == (0, 0, 6, "not shown")


@pytest.mark.parametrize("error", [OSError(28, "No space left on device"), PermissionError(13, "denied")])
def test_failing_to_keep_a_copy_touches_nothing(repo, monkeypatch, error):
    skill = read(repo)
    first = apply(repo, skill, propose(skill, "steps", "## Steps\nUse the new tool.\n"))
    after_first = skill_text(repo)
    from skillimprover import snapshots

    def broken(*_a, **_k):
        raise error

    monkeypatch.setattr(snapshots, "save", broken)
    from skillimprover.adapters.dispatch import FormatDispatcher
    from skillimprover.pipeline.apply import ApplyStage
    from skillimprover.pipeline.ingest import IngestStage
    from test_safety import make_test_stage

    stage = ApplyStage(FormatDispatcher(), IngestStage([SkillMdAdapter()]), make_test_stage(), make_log(repo), tool_version="t")
    second = stage.apply(first.skill, propose(first.skill, "notes", "## Notes\nNew.\n"), APPROVAL, "chg_00000008", None,
                         written_by_us=first.skill.content_hash)
    assert second.state is ChangeState.FAILED
    assert skill_text(repo) == after_first


def test_a_custom_log_path_keeps_the_first_edit_when_delivery_fails(repo, stand_in, monkeypatch, capsys):  # noqa: F811
    (repo / ".skillimprover").mkdir()
    (repo / ".skillimprover" / "config.yaml").write_text(
        "logging: {log_path: records/log.jsonl}\ndelivery: {default_targets: [download]}\n")
    from skillimprover import delivery
    from skillimprover.models import DeliveryResult, DeliveryStatus, DeliveryTarget

    real, calls = delivery.Deliverer.deliver, []

    def second_fails(self, skill, targets=None):
        calls.append(1)
        if len(calls) == 1:
            return real(self, skill, targets)
        return [DeliveryResult(DeliveryTarget.DOWNLOAD, DeliveryStatus.DELIVERY_FAILED, message="full")]

    monkeypatch.setattr(delivery.Deliverer, "deliver", second_fails)
    monkeypatch.setattr("builtins.input", lambda *_: "y")
    run_apply(repo, stand_in(two_edits))
    assert "Use the new tool." in skill_text(repo) and "Be careful." in skill_text(repo)


@pytest.mark.parametrize("hand_edit", [
    lambda text: text.replace("name: demo\n", "name: demo\n# my note\n"),
    lambda text: text.replace("\n## Notes", "\n\n## Notes"),
])
def test_rollback_refuses_to_overwrite_a_later_hand_edit(repo, stand_in, monkeypatch, capsys, hand_edit):  # noqa: F811
    monkeypatch.setattr("builtins.input", lambda *_: "y")
    run_apply(repo, stand_in(scripted_model))
    [change] = change_ids(capsys.readouterr().out)
    path = repo / "demo" / "SKILL.md"
    path.write_text(hand_edit(path.read_text()))
    mine = path.read_text()
    assert cli.main(["rollback", change, "--project-root", str(repo)]) == 1
    assert path.read_text() == mine


@pytest.mark.parametrize("header", [
    "---\nname: demo\ndescription: Reads  # keep: owner is X\n---\n",
    "---\nname: demo\ndescription: >-\n  Reads\n  # why the licence is MIT\nlicense: MIT\n---\n",
    "---\nname: demo\ndescription: &d Reads\n---\n",
])
def test_a_header_comment_or_anchor_is_never_dropped(tmp_path, header):
    skill, diff = describe(tmp_path, "Use for text.", header=header)
    before = (tmp_path / "demo" / "SKILL.md").read_text()
    with pytest.raises(OSError):
        SkillMdAdapter().write(skill, diff)
    assert (tmp_path / "demo" / "SKILL.md").read_text() == before


@pytest.mark.parametrize("header, echo", [
    ("---\nname: demo\ndescription: |\n  Reads PDFs\n---\n", "Reads PDFs"),
    ("---\nname: demo\ndescription: 'Reads  PDFs'\n---\n", "Reads  PDFs"),
])
def test_repeating_the_description_is_not_a_change(tmp_path, header, echo):
    _skill, diff = describe(tmp_path, echo, header=header)
    assert diff.new_description is None and not diff.hunk


def test_a_description_alone_is_not_scored(tmp_path, repo):
    skill, diff = describe(tmp_path, "Use for text.")
    gateway = judged(lambda response, position: 0.1)
    stage = TestStage(gateway, test_generator_model="m", judge_model="m", task_runner_model="m",
                      held_out_ratio=0.3, min_tests_for_held_out=2)
    result = stage.run(skill, diff, [TestCase("1", "t")], [TestCase("2", "u")])
    assert (result.status, result.tests_run, result.verdict, result.held_out_pass) == ("ok", 0, "not shown", None)
    assert gateway.calls == []


@pytest.mark.parametrize("old, new", [(0.75, 0.80), (0.30, 0.35), (0.65, 0.70)])
def test_the_margin_does_not_depend_on_rounding(repo, old, new):
    result = score(repo, judged(lambda response, position: new if response == "new" else old))
    assert result.ties == 6


def test_a_section_echoed_unchanged_does_not_make_it_testable(tmp_path):
    skill, _diff = describe(tmp_path, "Use for text.")
    reply = {"touched_sections": ["steps"], "new_text_by_section": {"steps": "## Steps\nOld."},
             "new_description": "Use for text.", "reason": "r", "evidence_ids": [], "risk_level": "low",
             "change_type": "description"}
    stage = ProposeStage(FakeGateway(lambda **kw: reply), model="m", max_diff_lines=40,
                         max_diff_lines_structural=150, section_scope_slack_lines=2)
    diff = stage.propose(skill, Finding(FindingCategory.BEHAVIOR, "vague", "low"), [], memory=MemoryContext.empty())
    assert diff.new_text_by_section == {} and diff.new_description == "Use for text."


def test_an_untested_edit_is_not_called_a_regression(repo, stand_in, monkeypatch, capsys):  # noqa: F811
    import sqlite3

    from skillimprover.pipeline.memory import MemoryStage

    MemoryStage(repo / ".skillimprover" / "memory.sqlite").record_baseline(read(repo).skill_id, 0.9, "2026-01-01")

    def describe_model(path, body):
        if "smallest possible fix" in body["messages"][0]["content"]:
            return chat(json.dumps({"touched_sections": [], "new_text_by_section": {},
                                    "new_description": "Reads PDFs well.", "reason": "r", "evidence_ids": [],
                                    "risk_level": "low", "change_type": "description"}))
        return scripted_model(path, body)

    monkeypatch.setattr("builtins.input", lambda *_: "y")
    assert run_apply(repo, stand_in(describe_model)) == 0
    assert "regression" not in capsys.readouterr().out
    with sqlite3.connect(str(repo / ".skillimprover" / "memory.sqlite")) as database:
        assert [r[0] for r in database.execute("SELECT score FROM test_baselines")] == [0.9]


def test_a_reworded_description_is_the_same_pull_request(tmp_path):
    assert describe(tmp_path, "Use for text.")[1].shape() == describe(tmp_path, "Use for text")[1].shape()
    assert describe(tmp_path, "Use for text.")[1].shape() != propose(describe(tmp_path, "x")[0], "steps", "## Steps\nN.").shape()


def test_a_hash_inside_a_word_is_not_a_comment(tmp_path):
    skill, diff = describe(tmp_path, "Helps with C# and F# code.", header="---\nname: demo\ndescription: Helps with C# code\n---\n")
    SkillMdAdapter().write(skill, diff)
    assert SkillMdAdapter().read(tmp_path / "demo").description == "Helps with C# and F# code."


@pytest.mark.parametrize("old, new, expected", [
    (0.95, 0.93, ChangeState.POST_APPLY_CHECK),  # seen live: judge noise, not a regression
    (0.95, 0.40, ChangeState.ROLLED_BACK),
])
def test_the_final_check_uses_the_same_margin_as_the_scoring(repo, old, new, expected):
    gateway = judged(lambda response, position: new if response == "new" else old)
    skill = read(repo)
    outcome = apply(repo, skill, propose(skill, "steps", "## Steps\nUse the new tool.\n"), TestCase("1", "t"), gateway)
    assert outcome.state is expected
