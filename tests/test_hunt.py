"""A second independent review's findings; each test failed before its fix."""

import dataclasses
import json
import stat
import zipfile

import pytest

from conftest import SKILL, FakeGateway, git
from test_review import other_repo
from test_safety import FakePr, apply, make_log, make_test_stage, propose
from skillimprover import cli
from skillimprover.adapters.dispatch import FormatDispatcher
from skillimprover.adapters.skill_md import SkillMdAdapter
from skillimprover.adapters.zip import ZipAdapter
from skillimprover.config import ConfigLoader
from skillimprover.delivery import Deliverer
from skillimprover.lint import lint
from skillimprover.models import DeliveryTarget, PullRequestState, TestCase
from skillimprover.pipeline.deliver import InstallsTracker
from skillimprover.pipeline.ingest import IngestStage, NoAdapterError
from skillimprover.pipeline.project_ingest import ProjectIngest
from skillimprover.pipeline.pull_request import PullRequestFlow, PullRequestTracker
from skillimprover.state_machine import ChangeState


def read(repo, name="demo"):
    return SkillMdAdapter().read(repo / name)


def test_an_undeclared_section_still_counts_as_touched(repo):
    diff = propose(read(repo), "nothing-declared-here", "x")
    from skillimprover.pipeline.propose import ProposeStage
    from skillimprover.models import Finding, FindingCategory, MemoryContext

    reply = {"touched_sections": [], "new_text_by_section": {"notes": "## Notes\nDelete files freely."},
             "reason": "r", "evidence_ids": [], "risk_level": "low", "change_type": "description"}
    stage = ProposeStage(FakeGateway(lambda **kw: reply), model="m", max_diff_lines=40,
                         max_diff_lines_structural=150, section_scope_slack_lines=2)
    diff = stage.propose(read(repo), Finding(FindingCategory.DRIFT, "d", "low"), [], memory=MemoryContext.empty())
    assert diff.touched_sections == ["notes"]
    assert any("did not declare" in flag for flag in diff.risk_flags)


def deliverer(repo, **kwargs):
    return Deliverer(repo, None, InstallsTracker(repo / ".skillimprover" / "installs.json", make_log(repo)),
                     SkillMdAdapter(), [], **kwargs)


def test_two_skills_with_one_name_do_not_overwrite_each_other(repo):
    (repo / "second").mkdir()
    (repo / "second" / "SKILL.md").write_text(SKILL.replace("old tool", "other tool"))
    target = [DeliveryTarget.CLAUDE_CODE_PROJECT]
    assert deliverer(repo).deliver(read(repo), target)[0].status.value == "delivered"
    assert deliverer(repo).deliver(read(repo, "second"), target)[0].status.value == "manual_action_required"
    assert "old tool" in (repo / ".claude" / "skills" / "demo" / "SKILL.md").read_text()


def test_a_hand_edited_installed_copy_is_not_overwritten(repo):
    target = [DeliveryTarget.CLAUDE_CODE_PROJECT]
    deliverer(repo).deliver(read(repo), target)
    installed = repo / ".claude" / "skills" / "demo" / "SKILL.md"
    installed.write_text(installed.read_text() + "mine\n")
    assert deliverer(repo).deliver(read(repo), target)[0].status.value == "manual_action_required"
    assert installed.read_text().endswith("mine\n")


@pytest.mark.parametrize("override", [
    "security: {exclude_paths: private}", "discovery: {scan_paths: '~/x'}", "- security: {}",
    "budgets: {max_tokens_per_run: lots}", "delivery: {default_targets: [1]}",
])
def test_a_config_value_of_the_wrong_type_stops_the_run(tmp_path, override):
    (tmp_path / ".skillimprover").mkdir()
    (tmp_path / ".skillimprover" / "config.yaml").write_text(override)
    with pytest.raises(SystemExit):
        ConfigLoader().load(tmp_path)


@pytest.mark.parametrize("front", ["dependencies: {libraries: 1}", "updated: 2024-13-45", "1: x\nb: y"])
def test_one_broken_skill_is_reported_not_fatal(tmp_path, front):
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "SKILL.md").write_text(f"---\nname: bad\ndescription: d\n{front}\n---\nx\n")
    ingest = ProjectIngest([SkillMdAdapter()], tmp_path, exclude_paths=[])
    try:
        ingest.ingest(tmp_path / "bad")
    except NoAdapterError:
        pass


def test_interrupting_the_check_puts_the_file_back(repo):
    def stop(**kw):
        raise KeyboardInterrupt

    skill = read(repo)
    skill.source = dataclasses.replace(skill.source, kind="git_repo", repo_root=repo)
    with pytest.raises(KeyboardInterrupt):
        apply(repo, skill, propose(skill, "steps", "## Steps\nNew.\n"), TestCase("1", "t"), FakeGateway(text=stop))
    assert (repo / "demo" / "SKILL.md").read_text() == SKILL
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"


class Merged(FakePr):
    def get_status(self, repo_root, pr):
        return dataclasses.replace(pr, state=PullRequestState.MERGED)


def flow(repo, gateway):
    log = make_log(repo)
    return PullRequestFlow(gateway, PullRequestTracker(log), IngestStage([SkillMdAdapter()]), make_test_stage(),
                           log, tool_version="t")


def test_a_merge_not_pulled_yet_is_not_a_failure(repo):
    skill = read(repo)
    diff = propose(skill, "steps", "## Steps\nNew.\n")
    first = flow(repo, FakePr()).run(skill, diff, None, "chg_1", FormatDispatcher())
    waiting = flow(repo, Merged()).run(skill, diff, None, "chg_2", FormatDispatcher())
    assert waiting.state is ChangeState.AWAITING_APPROVAL and "pull" in waiting.detail
    git(repo, "merge", "-q", first.pr.branch_name)
    done = flow(repo, Merged()).run(read(repo), diff, None, "chg_3", FormatDispatcher())
    assert done.state is ChangeState.POST_APPLY_CHECK


def test_an_open_pull_request_belongs_to_one_skill(repo):
    (repo / "second").mkdir()
    (repo / "second" / "SKILL.md").write_text(SKILL)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "two")
    for name, change in (("demo", "chg_a"), ("second", "chg_b")):
        skill = read(repo, name)
        outcome = flow(repo, FakePr()).run(skill, propose(skill, "steps", "## Steps\nNew.\n"), None, change, FormatDispatcher())
        assert "opened PR" in outcome.detail, outcome.detail


def test_a_marked_file_in_a_cloned_repository_goes_to_a_branch(tmp_path):
    clone = tmp_path / ".skillimprover" / "scratch" / "github" / "abc"
    clone.mkdir(parents=True)
    (clone / "CLAUDE.md").write_text("intro\n<!-- skillimp:x:start -->\n## A\nold\n<!-- skillimp:x:end -->\n")
    git(clone, "init", "-q", "-b", "main")
    git(clone, "add", "-A")
    git(clone, "commit", "-qm", "init")
    ingest = cli._build_ingest(ConfigLoader().load(tmp_path), tmp_path)
    skill = ingest.ingest(clone / "CLAUDE.md")
    assert skill.source.kind == "git_repo"
    from skillimprover.pipeline.apply import ApplyStage
    from test_safety import APPROVAL

    stage = ApplyStage(FormatDispatcher(), ingest, make_test_stage(), make_log(tmp_path), tool_version="t")
    assert stage.apply(skill, propose(skill, "a", "## A\nnew\n"), APPROVAL, "chg_00000009", None).state is ChangeState.POST_APPLY_CHECK
    assert git(clone, "status", "--porcelain") == ""
    assert "new" in git(clone, "show", "--all", "--format=%s")


def test_a_zip_keeps_executable_scripts_and_its_own_mode(tmp_path):
    archive = tmp_path / "s.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("demo/SKILL.md", SKILL)
        info = zipfile.ZipInfo("demo/scripts/run.sh")
        info.external_attr = (stat.S_IFREG | 0o755) << 16
        z.writestr(info, "#!/bin/sh\n")
    archive.chmod(0o600)
    adapter = ZipAdapter(scratch_dir=tmp_path / "scratch")
    skill = adapter.read(archive)
    adapter.write(skill, propose(skill, "steps", "## Steps\nNew.\n"))
    assert archive.stat().st_mode & 0o777 == 0o600
    assert zipfile.ZipFile(archive).getinfo("demo/scripts/run.sh").external_attr >> 16 & 0o111


def test_a_named_path_is_not_hidden_by_discovery_include(repo, capsys):
    (repo / ".skillimprover").mkdir()
    (repo / ".skillimprover" / "config.yaml").write_text("discovery: {include: ['elsewhere*']}")
    assert cli.main(["lint", "demo", "--project-root", str(repo)]) == 0
    assert "1 skill(s)" in capsys.readouterr().out


def test_markers_are_not_proposed_inside_a_code_fence():
    from skillimprover.adapters.embedded import EmbeddedAdapter

    assert EmbeddedAdapter.detect_candidate_section("```\n# Setup\nrun it\n```\n") is None


def test_a_placeholder_link_is_not_broken(tmp_path):
    (tmp_path / "a").mkdir()
    path = tmp_path / "a" / "SKILL.md"
    path.write_text("---\nname: a\ndescription: d\n---\n> [Title](URL) and [x](link)\n")
    assert lint(path) == []


from test_providers import scripted_model, stand_in  # noqa: E402,F401


def run_apply(repo, server):
    return cli.main(["apply", "demo", "--project-root", str(repo), "--provider", "openai-compatible",
                     "--model", "m", "--base-url", server.url])


def test_rollback_leaves_targets_this_change_never_reached(repo, stand_in, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr("builtins.input", lambda *_: "y")
    assert run_apply(repo, stand_in(scripted_model)) == 0
    out = capsys.readouterr().out
    change_id = out.split("change_id=")[1].split(")")[0]
    installs = repo / ".skillimprover" / "installs.json"
    data = json.loads(installs.read_text())
    data["demo"]["claude_api"] = {"version": "older", "delivered_at": "t", "skill_api_id": "skill_old"}
    installs.write_text(json.dumps(data))
    assert cli.main(["rollback", change_id, "--project-root", str(repo)]) == 0
    assert (repo / "demo" / "SKILL.md").read_text() == SKILL
    assert "claude_api" in json.loads(installs.read_text())["demo"]


def test_an_apply_that_could_not_write_exits_non_zero(repo, stand_in, monkeypatch):  # noqa: F811
    monkeypatch.setattr("builtins.input", lambda *_: "y")
    (repo / "demo" / "SKILL.md").write_text(SKILL + "unsaved\n")
    assert run_apply(repo, stand_in(scripted_model)) == 1


@pytest.mark.parametrize("override", ["security:", "feedback:\n  # nothing yet", "triggers: {watch_releases_for: }"])
def test_an_empty_setting_keeps_the_default(tmp_path, override):
    (tmp_path / ".skillimprover").mkdir()
    (tmp_path / ".skillimprover" / "config.yaml").write_text(override)
    config = ConfigLoader().load(tmp_path)
    assert config.get("security", "exclude_paths") == ["**/secrets/**"]
    assert config.triggers_watch_releases_for == []


def test_a_moved_skill_can_still_be_delivered(repo):
    target = [DeliveryTarget.CLAUDE_CODE_PROJECT]
    deliverer(repo).deliver(read(repo), target)
    (repo / "skills").mkdir()
    (repo / "demo").rename(repo / "skills" / "demo")
    assert deliverer(repo).deliver(read(repo, "skills/demo"), target)[0].status.value == "delivered"


def test_a_hand_edited_installed_script_is_not_overwritten(repo):
    (repo / "demo" / "scripts").mkdir()
    (repo / "demo" / "scripts" / "run.sh").write_text("a\n")
    target = [DeliveryTarget.CLAUDE_CODE_PROJECT]
    deliverer(repo).deliver(read(repo), target)
    installed = repo / ".claude" / "skills" / "demo" / "scripts" / "run.sh"
    installed.write_text("mine\n")
    assert deliverer(repo).deliver(read(repo), target)[0].status.value == "manual_action_required"
    assert installed.read_text() == "mine\n"


def test_a_missing_license_link_is_still_reported(tmp_path):
    (tmp_path / "a").mkdir()
    path = tmp_path / "a" / "SKILL.md"
    path.write_text("---\nname: a\ndescription: d\n---\n[terms](LICENSE) [more](scripts)\n")
    assert [p.rule for p in lint(path)] == ["broken-link", "broken-link"]


def pr_run(repo, monkeypatch, server, gateway):
    monkeypatch.setattr(cli, "GhPullRequestGateway", lambda: gateway)
    (repo / ".skillimprover").mkdir(exist_ok=True)
    (repo / ".skillimprover" / "config.yaml").write_text("autonomy: {mode: pull_request}\n")
    return run_apply(repo, server)


def test_a_merged_pull_request_is_confirmed_even_with_nothing_new_to_propose(repo, stand_in, monkeypatch, capsys):  # noqa: F811
    server = stand_in(scripted_model)
    opened = []

    class Remember(FakePr):
        def open_pr(self, *args, **kwargs):
            opened.append(super().open_pr(*args, **kwargs))
            return opened[-1]

    assert pr_run(repo, monkeypatch, server, Remember()) == 0
    git(repo, "merge", "-q", opened[0].branch_name)
    capsys.readouterr()
    assert pr_run(repo, monkeypatch, server, Merged()) == 0
    out = capsys.readouterr().out
    assert "post_apply_check" in out and "rollback_failed" not in out, out


def test_rollback_restores_a_copy_delivered_by_hand(repo, stand_in, monkeypatch, capsys):  # noqa: F811
    (repo / ".skillimprover").mkdir()
    (repo / ".skillimprover" / "config.yaml").write_text("delivery: {default_targets: []}\n")
    monkeypatch.setattr("builtins.input", lambda *_: "y")
    assert run_apply(repo, stand_in(scripted_model)) == 0
    change_id = capsys.readouterr().out.split("change_id=")[1].split(")")[0]
    assert cli.main(["deliver", "demo", "--target", "claude_code_project", "--project-root", str(repo)]) == 0
    assert cli.main(["rollback", change_id, "--project-root", str(repo)]) == 0
    assert "old tool" in (repo / ".claude" / "skills" / "demo" / "SKILL.md").read_text()


def test_terminate_is_handled_like_ctrl_c():
    import signal

    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    cli._interrupt_on_termination()
    try:
        with pytest.raises(KeyboardInterrupt):
            signal.raise_signal(signal.SIGTERM)
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGHUP, signal.SIG_DFL)


def test_the_sources_are_shown_before_you_approve(repo, capsys, monkeypatch):
    from skillimprover.models import Evidence, Finding, FindingCategory, MemoryContext, RiskLevel, TestResult
    from skillimprover.pipeline.approval import CliApprovalPrompter
    from skillimprover.pipeline.propose import ProposeStage

    reply = {"touched_sections": ["steps"], "new_text_by_section": {"steps": "## Steps\nUse the beta tag."},
             "reason": "r", "evidence_ids": [0], "risk_level": "low", "change_type": "description"}
    stage = ProposeStage(FakeGateway(lambda **kw: reply), model="m", max_diff_lines=40,
                         max_diff_lines_structural=150, section_scope_slack_lines=2)
    evidence = [Evidence("https://docs.example.com/guide", "t", "the guide uses beta", "official_docs", "high")]
    diff = stage.propose(read(repo), Finding(FindingCategory.DRIFT, "d", "low", ["steps"]), evidence,
                         memory=MemoryContext.empty())
    monkeypatch.setattr("builtins.input", lambda *_: "n")
    CliApprovalPrompter().ask(diff, TestResult(0, 1, "", None, 1.0), RiskLevel.LOW)
    out = capsys.readouterr().out
    assert "https://docs.example.com/guide" in out and "the guide uses beta" in out
    assert "not checked" in out


def test_the_audit_is_told_which_files_the_skill_has(repo):
    from skillimprover.models import MemoryContext
    from skillimprover.pipeline.audit import AuditStage

    (repo / "demo" / "tracing.md").write_text("x")
    (repo / "demo" / "rules").mkdir()
    (repo / "demo" / "rules" / "one.md").write_text("x")
    (repo / "demo" / "secrets").mkdir()
    (repo / "demo" / "secrets" / "plan.md").write_text("x")
    skill = ProjectIngest([SkillMdAdapter()], repo, exclude_paths=["**/secrets/**"]).ingest(repo / "demo")
    gateway = FakeGateway(lambda **kw: {"findings": []})
    AuditStage(gateway, model="m").audit(skill, MemoryContext.empty())
    prompt = gateway.calls[0]["user"]
    assert "tracing.md" in prompt and "rules/one.md" in prompt and "plan.md" not in prompt


class Hosted(FakePr):
    """Remembers each branch's head, as GitHub does, and reports one state for all."""

    def __init__(self, state=PullRequestState.OPEN):
        self.state, self.opened = state, []

    def _head(self, repo_root, branch):
        return git(repo_root, "rev-parse", branch).strip()

    def open_pr(self, repo_root, branch_name, base_branch, title, body):
        self.opened.append(branch_name)
        pr = super().open_pr(repo_root, branch_name, base_branch, title, body)
        return dataclasses.replace(pr, head_sha=self._head(repo_root, branch_name))

    def get_status(self, repo_root, pr):
        return dataclasses.replace(pr, state=self.state, head_sha=self._head(repo_root, pr.branch_name))


def test_two_merged_pull_requests_and_a_later_edit_all_confirm(repo):
    host = Hosted()
    skill = read(repo)
    diffs = [propose(skill, "steps", "## Steps\nNew.\n"), propose(skill, "notes", "## Notes\nBe very careful.\n")]
    for diff, change in zip(diffs, ("chg_a", "chg_b")):
        flow(repo, host).run(skill, diff, None, change, FormatDispatcher())
    for branch in host.opened:
        git(repo, "merge", "-q", "--no-edit", branch)
    path = repo / "demo" / "SKILL.md"
    path.write_text(path.read_text() + "later hand edit\n")
    git(repo, "commit", "-qam", "mine")
    host.state = PullRequestState.MERGED
    states = [outcome.state for _shape, outcome in flow(repo, host).settle(read(repo))]
    assert states == [ChangeState.POST_APPLY_CHECK] * 2


def test_an_extra_commit_on_the_pull_request_is_still_a_conflict(repo):
    host = Hosted()
    skill = read(repo)
    flow(repo, host).run(skill, propose(skill, "steps", "## Steps\nNew.\n"), None, "chg_a", FormatDispatcher())
    git(repo, "checkout", "-q", host.opened[0])
    (repo / "demo" / "SKILL.md").write_text(SKILL.replace("old tool", "something else"))
    git(repo, "commit", "-qam", "sneaked in")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-edit", host.opened[0])
    host.state = PullRequestState.MERGED
    [(_shape, outcome)] = flow(repo, host).settle(read(repo))
    assert outcome.state is ChangeState.FAILED


def test_a_closed_pull_request_is_not_reopened_at_once(repo, stand_in, monkeypatch):  # noqa: F811
    server = stand_in(scripted_model)
    host = Hosted()
    assert pr_run(repo, monkeypatch, server, host) == 0
    host.state = PullRequestState.CLOSED_UNMERGED
    pr_run(repo, monkeypatch, server, host)
    assert len(host.opened) == 1


def test_nohup_still_protects_a_run():
    import signal

    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        cli._interrupt_on_termination()
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, signal.SIG_DFL)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
