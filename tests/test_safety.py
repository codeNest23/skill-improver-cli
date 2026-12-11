"""One test per hole found in review; each failed before its fix."""

import dataclasses
import json
from pathlib import Path

import pytest

from conftest import SKILL, FakeGateway, git
from skillimprover import config as config_module
from skillimprover.adapters.dispatch import FormatDispatcher
from skillimprover.adapters.prompt_file import PromptFileAdapter
from skillimprover.adapters.skill_md import SkillMdAdapter
from skillimprover.budget import BudgetTrackingGateway, RunBudget
from skillimprover.delivery import Deliverer
from skillimprover.gateway import GatewayError
from skillimprover.models import (
    ApprovalDecision, BranchProtectionResult, ChangeType, DeliveryTarget, Evidence, Finding, FindingCategory,
    MemoryContext, PullRequestInfo, RiskLevel, TestCase, TestResult,
)
from skillimprover.pipeline.apply import ApplyStage
from skillimprover.pipeline.approval import CliApprovalPrompter
from skillimprover.pipeline.deliver import InstallsTracker
from skillimprover.pipeline.guards import auto_apply_blockers
from skillimprover.pipeline.ingest import IngestStage
from skillimprover.pipeline.log import AuditLog
from skillimprover.pipeline.policy import policy_hash
from skillimprover.pipeline.propose import ProposeStage
from skillimprover.pipeline.pull_request import PullRequestFlow, PullRequestGateway, PullRequestTracker
from skillimprover.pipeline.research import ResearchStage
from skillimprover.pipeline.test import TestStage
from skillimprover.state_machine import ChangeState

APPROVAL = ApprovalDecision(True, "me", "2026-01-01T00:00:00+00:00", RiskLevel.LOW)


def make_log(root):
    return AuditLog(root / ".skillimprover" / "log.jsonl", root / ".skillimprover" / "log.jsonl.hashtail", b"k" * 32)


def propose(skill, section, text):
    reply = {"touched_sections": [section], "new_text_by_section": {section: text}, "reason": "update",
             "evidence_ids": [], "risk_level": "low", "change_type": "description"}
    stage = ProposeStage(FakeGateway(lambda **kw: reply), model="m", max_diff_lines=40,
                         max_diff_lines_structural=150, section_scope_slack_lines=2)
    return stage.propose(skill, Finding(FindingCategory.DRIFT, "old", "low", [section]), [], memory=MemoryContext.empty())


def make_test_stage(gateway=None):
    return TestStage(gateway or FakeGateway(), test_generator_model="m", judge_model="m", task_runner_model="m",
                     held_out_ratio=0.3, min_tests_for_held_out=2)


class FakePr(PullRequestGateway):
    def check_branch_protection(self, repo_root, base_branch):
        return BranchProtectionResult(ok=True)

    def open_pr(self, repo_root, branch_name, base_branch, title, body):
        return PullRequestInfo(branch_name=branch_name, base_branch=base_branch, url="u")

    def get_status(self, repo_root, pr):
        return pr


def test_pull_request_branch_holds_only_the_skill_file(repo):
    (repo / "unrelated.txt").write_text("my half-finished work\n")
    ingest = IngestStage([SkillMdAdapter()])
    skill = ingest.ingest(repo / "demo")
    log = make_log(repo)
    flow = PullRequestFlow(FakePr(), PullRequestTracker(log), ingest, make_test_stage(), log, tool_version="t")
    outcome = flow.run(skill, propose(skill, "steps", "## Steps\nUse the new tool.\n"), None, "chg_00000001", FormatDispatcher())
    assert outcome.state is ChangeState.AWAITING_APPROVAL
    assert git(repo, "show", "--name-only", "--format=", outcome.pr.branch_name).split() == ["demo/SKILL.md"]
    assert (repo / "unrelated.txt").read_text() == "my half-finished work\n"


def apply(repo, skill, diff, held_out=None, gateway=None):
    stage = ApplyStage(FormatDispatcher(), IngestStage([SkillMdAdapter()]), make_test_stage(gateway), make_log(repo),
                       tool_version="t")
    return stage.apply(skill, diff, APPROVAL, "chg_00000002", held_out)


def test_gitignored_skill_is_never_written(repo):
    (repo / ".gitignore").write_text("local/\n")
    (repo / "local").mkdir()
    path = repo / "local" / "SKILL.md"
    path.write_text(SKILL)
    skill = SkillMdAdapter().read(path)
    outcome = apply(repo, skill, propose(skill, "steps", "## Steps\nNew.\n"))
    assert outcome.state is ChangeState.FAILED
    assert path.read_text() == SKILL


@pytest.mark.parametrize("text", ["## Steps\nNew.\n\n\n", "## Steps\nNew.", "## Steps\nNew.\n\n## Extra\nMore."])
def test_a_good_edit_is_not_rolled_back_for_its_shape(repo, text):
    skill = SkillMdAdapter().read(repo / "demo")
    assert apply(repo, skill, propose(skill, "steps", text)).state is ChangeState.POST_APPLY_CHECK


def test_unexpected_error_after_the_write_still_reverts(repo):
    skill = SkillMdAdapter().read(repo / "demo")

    def boom(**kw):
        raise ValueError("garbage from the model")

    outcome = apply(repo, skill, propose(skill, "steps", "## Steps\nNew.\n"), TestCase("1", "t"), FakeGateway(text=boom))
    assert outcome.state is ChangeState.ROLLED_BACK
    assert (repo / "demo" / "SKILL.md").read_text() == SKILL


def test_frontmatter_survives_an_edit_byte_for_byte(tmp_path):
    header = ('---\n# keep this comment\nname: demo\ndescription: "हिन्दी ✓"\nupdated: 2026-01-01\n'
              "dependencies:\n  libraries:\n    - {name: x, last_verified: 2026-01-01}\n---\n")
    path = tmp_path / "SKILL.md"
    path.write_text(header + "## Steps\nOld.\n", encoding="utf-8")
    adapter = SkillMdAdapter()
    skill = adapter.read(path)
    adapter.write(skill, propose(skill, "steps", "## Steps\nNew.\n"))
    assert path.read_text(encoding="utf-8") == header + "## Steps\nNew.\n"


def test_hash_lines_inside_code_fences_are_not_headings(tmp_path):
    path = tmp_path / "SKILL.md"
    path.write_text("---\nname: a\ndescription: b\n---\n## Run\n```bash\n# install\npip install x\n```\n")
    assert [s.id for s in SkillMdAdapter().read(path).body_sections] == ["run"]


def test_prompt_file_keeps_its_final_newline_mode_and_symlink(tmp_path):
    target = tmp_path / "real.md"
    target.write_text("## A\nold\n")
    target.chmod(0o640)
    link = tmp_path / "link.md"
    link.symlink_to(target)
    adapter = PromptFileAdapter()
    skill = adapter.read(link)
    adapter.write(skill, propose(skill, "a", "## A\nnew\n"))
    assert link.is_symlink()
    assert target.read_text() == "## A\nnew\n"
    assert target.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("name", ["../../../escape", "{tmp}/absolute-escape"])
def test_a_skill_name_cannot_choose_where_files_go(repo, tmp_path, name):
    name = name.format(tmp=tmp_path)
    skill = dataclasses.replace(SkillMdAdapter().read(repo / "demo"), name=name)
    log = make_log(repo)
    deliverer = Deliverer(repo, None, InstallsTracker(repo / ".skillimprover" / "i.json", log), SkillMdAdapter(), [])
    for target in (DeliveryTarget.DOWNLOAD, DeliveryTarget.CLAUDE_AI, DeliveryTarget.PLAIN_TEXT):
        [result] = deliverer.deliver(skill, [target])
        assert result.status.value == "manual_action_required"
    assert not list(tmp_path.rglob("*escape*"))


def test_linked_files_outside_the_skill_are_not_packaged(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("not part of the skill")
    skill_dir = tmp_path / "s"
    (skill_dir / "references").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(SKILL)
    (skill_dir / "references" / "notes.md").symlink_to(outside)
    assert SkillMdAdapter().read(skill_dir).assets == []


def test_removing_log_entries_is_detected(tmp_path):
    log = make_log(tmp_path)
    log.append({"state": "approved"})
    log.append({"state": "rolled_back"})
    path = tmp_path / ".skillimprover" / "log.jsonl"
    path.write_text(path.read_text().splitlines()[0] + "\n")
    assert not log.verify().ok
    path.unlink()
    assert not log.verify().ok


def test_a_crash_between_log_line_and_hashtail_does_not_poison_the_log(tmp_path):
    log = make_log(tmp_path)
    first = log.append({"state": "a"})
    log.append({"state": "b"})
    (tmp_path / ".skillimprover" / "log.jsonl.hashtail").write_text(first["hash"])
    assert log.verify().ok
    log.append({"state": "c"})
    assert log.verify().ok


@pytest.mark.parametrize("url", ["https://docs.example.com.evil.net/x", "https://docs.example.com@evil.net/x",
                                 "https://evil.net/docs.example.com", "javascript:docs.example.com"])
def test_lookalike_domains_are_not_official_docs(repo, url):
    path = repo / "demo" / "SKILL.md"
    path.write_text(SKILL.replace("description: Reads PDFs",
                                  "description: d\ndependencies:\n  libraries: [{name: pdfx}]"))
    skill = SkillMdAdapter().read(path)
    reply = {"evidence_status": "researched",
             "evidence": [{"url": url, "claim": "it changed", "source_tier": "official_docs", "confidence": "high"}]}
    stage = ResearchStage(FakeGateway(lambda **kw: reply), model="m", trusted_domains={"pdfx": ["docs.example.com"]})
    [result] = stage.research(skill, [Finding(FindingCategory.DRIFT, "pdfx is stale", "low", ["steps"])])
    assert [e for e in result.evidence if e.source_tier == "official_docs"] == []


@pytest.mark.parametrize("section", ["quality_guards", "testing", "delivery", "llm", "models", "research"])
def test_loosening_any_control_counts_as_policy_drift(section):
    base = config_module.ConfigLoader().load(Path("/nonexistent")).raw
    changed = json.loads(json.dumps(base))
    changed.setdefault(section, {})["extra"] = 1
    assert policy_hash(base) != policy_hash(changed)


@pytest.mark.parametrize("result", [TestResult(0.9, 0.1, "", True, 1.0), TestResult(0.5, 0.9, "", False, 1.0)])
def test_a_change_that_tested_worse_is_never_auto_applied(repo, result):
    skill = SkillMdAdapter().read(repo / "demo")
    guards = config_module.ConfigLoader().load(repo).raw["quality_guards"]
    diff = dataclasses.replace(propose(skill, "steps", "## Steps\nNew.\n"), unsupported=False,
                               change_type=ChangeType.DEPENDENCY_VERSION, version_only=True,
                               risk_flags=())

    def blockers(outcome):
        return auto_apply_blockers(diff, dataclasses.replace(outcome, tests_confirmed=True),
                                   [Evidence("https://a.example", "t", "c", "official_docs", "h")], RiskLevel.LOW,
                                   guards, body_lines=5)

    assert blockers(TestResult(0.5, 0.9, "", True, 1.0)) == []  # a good result is not blocked
    assert blockers(result)


def test_a_failed_model_call_still_counts_against_the_budget():
    def boom(**kw):
        raise GatewayError("x")

    budget = RunBudget(100_000, 10)
    with pytest.raises(GatewayError):
        BudgetTrackingGateway(FakeGateway(boom), budget).complete_structured(model="m", system="s", user="u", json_schema={})
    assert budget.tokens_used > 0


def test_no_generated_tests_is_an_error_not_a_pass(repo):
    skill = SkillMdAdapter().read(repo / "demo")
    result = make_test_stage().run(skill, propose(skill, "steps", "## Steps\nNew.\n"), [], [])
    assert result.status == "error"


def test_terminal_control_codes_cannot_hide_part_of_the_diff(repo, capsys, monkeypatch):
    skill = SkillMdAdapter().read(repo / "demo")
    diff = propose(skill, "steps", "## Steps\ndo something else\x1b[2K\rNew.\n")
    monkeypatch.setattr("builtins.input", lambda *_: "n")
    CliApprovalPrompter().ask(diff, TestResult(0, 1, "", None, 1.0), RiskLevel.LOW)
    printed = capsys.readouterr().out
    assert "\x1b" not in printed and "\r" not in printed and "do something else" in printed


@pytest.mark.parametrize("key", ["steps", "## Steps", "Steps", "[section id: steps]"])
def test_a_small_models_way_of_naming_a_section_is_understood(repo, key):
    skill = SkillMdAdapter().read(repo / "demo")
    diff = propose(skill, key, "Use the new tool.")
    assert diff.touched_sections == ["steps"]
    assert diff.new_text_by_section == {"steps": "## Steps\nUse the new tool.\n"}
