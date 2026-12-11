"""`skillimp feedback` and `skillimp monitor` (plan.md §12 P8) — the wiring
that closes the continuous loop. Kept out of cli.py, which is already past
the file-length guideline."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from skillimprover import __version__ as _TOOL_VERSION
from skillimprover import cli
from skillimprover.budget import BudgetExceededError
from skillimprover.cli_common import Session
from skillimprover.gateway import GatewayError, ModelGateway
from skillimprover.git_utils import current_user_identity
from skillimprover.locks import LockWaitTimeout
from skillimprover.models import Finding, FindingCategory, MemoryContext, SkillModel
from skillimprover.pipeline.audit import AuditStage
from skillimprover.pipeline.feedback import FeedbackLogUntrusted, FeedbackStage
from skillimprover.pipeline.horizon_scan import HorizonScanStage
from skillimprover.pipeline.ingest import IngestStage, NoAdapterError
from skillimprover.pipeline.monitor import ModelAdvisoryChecker, MonitorStage, MonitorStore, Trigger, TriggerKind
from skillimprover.pipeline.release_watch import PyPiReleaseChecker, ReleaseWatchStage, ReleaseWatermarkStore
from skillimprover.pipeline.research import ResearchStage
from skillimprover.state_machine import ChangeState

# An outcome in one of these states leaves its trigger queued for a later run.
_UNFINISHED_STATES = {ChangeState.FAILED.value, ChangeState.ROLLBACK_FAILED.value, ChangeState.AWAITING_APPROVAL.value}


def _is_interactive() -> bool:
    return sys.stdin.isatty()


class _FixedFindings:
    """Finding source for a trigger that already knows its finding."""

    def __init__(self, findings: list[Finding]):
        self._findings = findings

    def audit(self, _skill: SkillModel, _memory: MemoryContext) -> list[Finding]:
        return list(self._findings)


class _AuditPlus:
    """Audit has no tools, so it cannot know about the release or advisory
    that triggered it — carry that fact alongside what it finds."""

    def __init__(self, audit: AuditStage, extra: Finding):
        self._audit = audit
        self._extra = extra

    def audit(self, skill: SkillModel, memory: MemoryContext) -> list[Finding]:
        return [self._extra, *self._audit.audit(skill, memory)]


class _Session(Session):
    def feedback(self) -> FeedbackStage:
        return FeedbackStage(
            cli._build_audit_log(self.config, self.root),
            min_occurrences=self.config.feedback_min_occurrences,
            window_days=self.config.feedback_window_days,
            tool_version=_TOOL_VERSION,
            lock=self.locks.hold,
        )

    def knowledge(self):
        return cli._build_knowledge_repository(self.config, self.root)

    def store(self) -> MonitorStore:
        return MonitorStore(cli._memory_db_path(self.root))


def _report_materialized(feedback: FeedbackStage, skill: SkillModel) -> None:
    for entry in feedback.materialize(skill.skill_id):
        print(
            f"feedback finding {entry['finding_id']} created from {entry['occurrences']} reports — "
            "run `skillimp monitor tick` then `skillimp monitor run` to act on it"
        )


def _run_feedback_add(args: argparse.Namespace) -> int:
    session = _Session(args)
    if not session.config.feedback_manual_command:
        print("feedback.manual_command is false in config")
        return 1
    skill = session.skill_named(args.skill)
    if args.section and args.section not in skill.section_ids():
        print(f"unknown section {args.section!r}; this skill has: {', '.join(sorted(skill.section_ids()))}")
        return 1
    feedback = session.feedback()
    report = feedback.record(
        skill.name, skill.skill_id, args.note, actor_id=current_user_identity(), section=args.section
    )
    print(f"recorded {report['report_id']} for {skill.name}")
    _report_materialized(feedback, skill)
    return 0


def _run_feedback_list(args: argparse.Namespace) -> int:
    session = _Session(args)
    skill_id = session.skill_named(args.skill).skill_id if args.skill else None
    trusted, quarantined = session.feedback().reports(skill_id)
    if not trusted and not quarantined:
        print("no feedback recorded")
    for report in trusted:
        text = report.get("note") or f"local signal: {report.get('category')}"
        print(f"{report['report_id']} {report['ts'][:10]} {report['skill']} [{report.get('section') or '-'}] {text}")
    for report in quarantined:
        print(f"quarantined (unverifiable actor): {report.get('report_id')}")
    return 0


def _run_feedback_scan(args: argparse.Namespace) -> int:
    session = _Session(args)
    if not session.config.feedback_automated_local_signals:
        print("feedback.automated_local_signals is false in config — transcript scanning is opt-in")
        return 1
    skill = session.skill_named(args.skill)
    feedback = session.feedback()
    for transcript in args.transcripts:
        recorded = feedback.record_local_signals(
            skill,
            transcript.read_text(encoding="utf-8", errors="replace"),
            actor_id=current_user_identity(),
            session_id=str(transcript.resolve()),
        )
        print(f"{transcript}: {len(recorded)} new signal(s)")
    _report_materialized(feedback, skill)
    return 0


def _run_monitor_tick(args: argparse.Namespace) -> int:
    session = _Session(args)
    config = session.config
    skills = session.skills()
    feedback = session.feedback()
    for skill in skills:
        _report_materialized(feedback, skill)

    advisories = None
    if config.triggers_security_watch:
        try:
            gateway = cli._build_gateway(config)
            if not gateway.supports_web_search:
                raise SystemExit(f"{config.raw['llm']['provider']} has no web search")
            advisories = ModelAdvisoryChecker(gateway, model=config.writer_model)
        except SystemExit as exc:
            print(f"warning: security watch skipped: {exc}")

    monitor = MonitorStage(
        session.store(),
        horizon_cadence_days=config.horizon_scan_cadence_days if config.horizon_scan_enabled else None,
        advisories=advisories,
        security_check_hours=config.triggers_security_watch_check_hours,
        release_watch=ReleaseWatchStage(
            PyPiReleaseChecker(), ReleaseWatermarkStore(session.root / ".skillimprover" / "release_watermarks.json")
        ),
        watched=config.triggers_watch_releases_for,
        knowledge=session.knowledge(),
        pending_feedback=feedback.pending,
    )
    result = monitor.tick(skills)
    for error in result.errors:
        print(f"warning: {error}")
    for trigger in result.enqueued:
        print(f"enqueued {trigger.kind.value}: {trigger.skill_path}")
    print(f"{len(result.enqueued)} new trigger(s), {len(session.store().pending())} queued")
    return 1 if result.errors else 0


class _TriggerRunner:
    """Runs one queued trigger through the ordinary pipeline — same
    Research, Test and Approval gates as a manual `apply`."""

    def __init__(self, session: _Session, gateway: ModelGateway, mode: str):
        self._session = session
        self._gateway = gateway
        self._mode = mode
        self._dry_run = mode == "dry_run"
        self._monitor = MonitorStage(session.store())

    def run(self, trigger: Trigger) -> bool:
        """False if the run hit an error and the trigger was kept."""
        try:
            with self._session.locks.hold(trigger.skill_id):
                if not self._session.store().is_pending(trigger.trigger_id):
                    return True  # another process finished it while we waited
                return self._run_locked(trigger)
        except LockWaitTimeout as exc:
            print(f"{trigger.skill_path}: {exc}")
            return False

    def _run_locked(self, trigger: Trigger) -> bool:
        try:
            skill = self._session.ingest.ingest(trigger.skill_path)
        except (NoAdapterError, OSError) as exc:
            print(f"dropping {trigger.kind.value} trigger: {trigger.skill_path} can no longer be read ({exc})")
            self._monitor.complete(trigger)
            return True

        print(f"-- {trigger.kind.value}: {skill.name}")
        if trigger.kind is TriggerKind.REVALIDATE:
            return self._revalidate(trigger, skill)
        return self._pipeline(trigger, skill)

    def _pipeline(self, trigger: Trigger, skill: SkillModel) -> bool:
        feedback = self._session.feedback()
        source = self._finding_source(trigger, skill, feedback)
        if source is None:
            self._monitor.complete(trigger)
            return True

        config, root = self._session.config, self._session.root
        runner = cli._build_audit_runner(
            config, self._gateway, root,
            with_knowledge_cache=not self._dry_run,
            audit=source,
            locks=self._session.locks,
        )
        result, outcomes = cli._build_apply_runner(config, self._gateway, root, runner, self._mode).run_one(trigger.skill_path)

        error = result.error or result.research_error or result.propose_test_error
        if error:
            print(f"error: {error} (trigger kept)")
            return False
        held_back = sum(1 for proposal in result.proposals if proposal is None)
        if held_back:
            print(f"{held_back} opportunity finding(s) not proposed: not enough corroborating evidence")
        print(cli.TextReportFormatter().format_change_outcomes(outcomes))

        if self._dry_run or any(o.state in _UNFINISHED_STATES for o in outcomes):
            return True
        if trigger.kind is TriggerKind.HORIZON_SCAN and not result.findings:
            cli._build_audit_log(config, root).append(
                {"state": "horizon_scan_no_opportunity", "skill": skill.name, "tool_version": _TOOL_VERSION}
            )
        if trigger.kind is TriggerKind.FEEDBACK:
            feedback.mark_processed(trigger.detail["finding_id"])
        self._monitor.complete(trigger)
        return True

    def _finding_source(self, trigger: Trigger, skill: SkillModel, feedback: FeedbackStage):
        config = self._session.config
        if trigger.kind is TriggerKind.HORIZON_SCAN:
            scan = HorizonScanStage(
                self._gateway, model=config.writer_model,
                max_search_uses=config.horizon_scan_max_searches_per_skill, knowledge=self._session.knowledge(),
            )
            return cli._HorizonScanAsAudit(scan)
        if trigger.kind is TriggerKind.FEEDBACK:
            entry = next((e for e in feedback.pending() if e["finding_id"] == trigger.detail["finding_id"]), None)
            return _FixedFindings([feedback.to_finding(entry)]) if entry else None

        name = trigger.detail["dependency"]
        if trigger.kind is TriggerKind.SECURITY:
            detail = (
                f"Security advisory {trigger.detail['advisory_id']} reported for {name}: "
                f"{trigger.detail['summary']} ({trigger.detail['url']})"
            )
            severity = "high"
        else:
            detail = f"{name} has a new release; check whether the skill's pin and instructions are still current"
            severity = "medium"
        sections = [s.id for s in skill.body_sections if name.lower() in s.text.lower()]
        extra = Finding(FindingCategory.DRIFT, detail, severity, sections=sections)
        return _AuditPlus(AuditStage(self._gateway, model=config.writer_model), extra)

    def _revalidate(self, trigger: Trigger, skill: SkillModel) -> bool:
        """plan.md §7: an expired knowledge entry goes back through
        Research only — no diff is proposed."""
        subject_key, claim = trigger.detail["subject_key"], trigger.detail["claim"]
        if self._dry_run:
            print(f"would revalidate {subject_key}")
            return True
        kind, name = subject_key.split(":", 1)
        detail = claim if name.lower() in claim.lower() else f"{name}: {claim}"
        declared = {t.name for t in skill.dependencies.techniques}
        if kind == "topic" and name not in declared:
            finding = Finding(FindingCategory.OPPORTUNITY, detail, "low", candidate={"name": name, "claim": claim})
        else:
            finding = Finding(FindingCategory.DRIFT, detail, "low")
        config = self._session.config
        if not self._gateway.supports_web_search:
            print(f"error: revalidating {subject_key} needs a provider with web search (trigger kept)")
            return False
        research = ResearchStage(
            self._gateway, model=config.writer_model, trusted_domains=config.research_trusted_domains,
            max_search_uses=config.research_max_sources_per_finding, knowledge=self._session.knowledge(),
            reuse_evidence_tier_floor=config.quality_guards_evidence_tier_floor_low,
        )
        try:
            [result] = research.research(skill, [finding])
        except (GatewayError, BudgetExceededError) as exc:
            print(f"error: revalidation failed: {exc} (trigger kept)")
            return False
        print(f"revalidated {subject_key}: {result.status.value}")
        self._monitor.complete(trigger)
        return True


def _run_monitor_run(args: argparse.Namespace) -> int:
    session = _Session(args)
    pending = session.store().pending()
    if not pending:
        print("nothing queued")
        return 0

    mode = "dry_run" if args.dry_run else session.config.raw["autonomy"]["mode"]
    if mode == "review" and not _is_interactive():
        # Checked before any model call: nobody is there to answer the approval prompt.
        print(
            f"{len(pending)} trigger(s) queued, but review mode needs a terminal to approve changes. "
            "Run this interactively, use --dry-run, or set autonomy.mode: pull_request."
        )
        return 1

    runner = _TriggerRunner(session, cli._build_gateway(session.config), mode)
    succeeded = [runner.run(trigger) for trigger in pending]
    if mode != "dry_run":
        cli._commit_hashtail(session.config, session.root)
    return 0 if all(succeeded) else 1


def _handled(handler):
    def run(args: argparse.Namespace) -> int:
        try:
            return handler(args)
        except (FeedbackLogUntrusted, LockWaitTimeout) as exc:
            print(exc)
            return 1

    return run


def _add_command(subparsers, name: str, help_text: str, handler) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(name, help=help_text)
    parser.add_argument("--project-root", default=".", help="project root (default: current directory)")
    parser.set_defaults(handler=_handled(handler))
    return parser


def register(subparsers) -> None:
    feedback = subparsers.add_parser("feedback", help="report how a skill went wrong (stage 3F)")
    commands = feedback.add_subparsers(dest="feedback_command", required=True)
    add = _add_command(commands, "add", "record one report", _run_feedback_add)
    add.add_argument("skill", help="skill name or path")
    add.add_argument("note", help="what went wrong")
    add.add_argument("--section", help="section id the report is about")
    listing = _add_command(commands, "list", "show recorded reports", _run_feedback_list)
    listing.add_argument("skill", nargs="?", help="skill name or path")
    scan = _add_command(commands, "scan", "extract signals from local session logs (opt-in)", _run_feedback_scan)
    scan.add_argument("skill", help="skill name or path")
    scan.add_argument("transcripts", nargs="+", type=Path, help="local session log files")

    monitor = subparsers.add_parser("monitor", help="the continuous-evolution loop (stage 9.5)")
    commands = monitor.add_subparsers(dest="monitor_command", required=True)
    _add_command(commands, "tick", "queue whatever has come due", _run_monitor_tick)
    run = _add_command(commands, "run", "run queued triggers through the pipeline", _run_monitor_run)
    run.add_argument("--dry-run", action="store_true", help="propose and test only; triggers stay queued")
