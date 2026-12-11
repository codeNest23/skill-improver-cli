"""`skillimp status`, `deliver` and `rollback` (plan.md §6, §9)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path

from skillimprover import cli, git_utils, snapshots
from skillimprover.cli_common import Session, add_command
from skillimprover.models import DeliveryTarget
from skillimprover.state_machine import ChangeState


def installs_from_log(entries: list[dict]) -> dict[tuple[str, str], dict]:
    """plan.md §9: the log, not installs.json, is the source of truth."""
    installs: dict[tuple[str, str], dict] = {}
    for entry in entries:
        if entry.get("state") != "installs_updated":
            continue
        key = (entry["skill"], entry["target"])
        if entry.get("entry"):
            installs[key] = entry["entry"]
        else:
            installs.pop(key, None)
    return installs


def versions_behind(entries: list[dict], skill_id: str, installed: str, current: str) -> str:
    if installed == current:
        return "up to date"
    applied = [
        e["version_after"] for e in entries
        if e.get("skill_id") == skill_id and e.get("state") == "applied" and e.get("apply_phase") == "confirmed"
    ]
    if installed in applied and current in applied:
        count = len(applied) - applied.index(installed) - 1
        return f"{count} version(s) behind local"
    return "differs from local"


def open_approvals(entries: list[dict]) -> list[dict]:
    last: dict[str, dict] = {}
    for entry in entries:
        if entry.get("change_id") and entry.get("state") not in ("tested", "proposed"):
            last[entry["change_id"]] = entry
    return [e for e in last.values() if e.get("state") == "awaiting_approval"]


def _run_status(args: argparse.Namespace) -> int:
    session = Session(args)
    log = cli._build_audit_log(session.config, session.root)
    entries = log.read_all()
    installs = installs_from_log(entries)
    for skill in session.skills():
        print(f"{skill.name} ({skill.format}) {skill.content_hash[:7]}")
        for (name, target), record in sorted(installs.items()):
            if name == skill.name:
                state = versions_behind(entries, skill.skill_id, record["version"], skill.content_hash)
                print(f"  {target}: {state}")

    policy = session.config.raw["autonomy"].get("policy") or {}
    timeout = policy.get("approval_timeout_hours")
    for entry in open_approvals(entries):
        age = datetime.now(timezone.utc) - datetime.fromisoformat(entry["ts"])
        hours = age.total_seconds() / 3600
        stale = " STALE" if timeout is not None and hours > timeout else ""
        # Reporting only: a timeout never approves or rejects anything.
        print(f"awaiting_approval: {entry['change_id']} {entry.get('skill')} ({hours:.0f}h){stale}")
    for entry in log.find_unconfirmed_applies():
        print(f"apply_unconfirmed: change_id={entry.get('change_id')} skill={entry.get('skill')}")
    for entry in cli._unchecked_applies(log):
        print(f"apply_unchecked: change_id={entry.get('change_id')} skill={entry.get('skill')} — "
              "the edit was never checked: review it with git diff, then commit or revert it")
    return 0


def _deliverer(session: Session):
    config, root = session.config, session.root
    return cli._build_deliverer(config, root, cli._build_audit_log(config, root))


def _run_deliver(args: argparse.Namespace) -> int:
    session = Session(args)
    skill = session.skill_named(args.skill)
    targets = [DeliveryTarget(t) for t in args.target] if args.target else None
    with session.locks.hold(skill.skill_id):
        results = _deliverer(session).deliver(skill, targets)
    for result in results:
        print(f"{result.target.value}: {result.status.value} {result.installed_path_or_url or ''} {result.message or ''}".rstrip())
    return 1 if any(r.status.value == "delivery_failed" for r in results) else 0


def _run_rollback(args: argparse.Namespace) -> int:
    session = Session(args)
    log = cli._build_audit_log(session.config, session.root)
    verification = log.verify()
    if not verification.ok:
        print(f"refusing: the log is untrusted at entry {verification.broken_at}: {verification.reason}")
        return 1
    entries = [e for e in log.read_all() if e.get("change_id") == args.change_id]
    applied = next((e for e in entries if e.get("state") == "applied" and e.get("apply_phase") == "confirmed"), None)
    if applied is None or "path" not in applied:
        print(f"{args.change_id}: no applied change with a recorded file")
        return 1
    if any(e.get("state") == "rolled_back" for e in entries):
        print(f"{args.change_id}: already rolled back")
        return 1

    path = Path(applied["path"])
    skill = session.ingest.ingest(path)
    repo = git_utils.find_repo_root(path)
    with session.locks.hold(skill.skill_id):
        journal = cli._build_journal(session.config, log)
        retry = (any(x.get("state") == "rollback_failed" for x in entries)
                 and skill.content_hash == applied.get("version_before"))  # the file is back, a copy is not
        if not retry:
            if skill.content_hash != applied["version_after"]:
                print(f"{path} has changed since this was applied; revert it by hand")
                return 1
            # The content hash covers neither header comments nor a zip's other files.
            if applied.get("file_sha") and snapshots.file_hash(path) != applied["file_sha"]:
                print(f"{path} has changed since this was applied; revert it by hand")
                return 1
            if repo is None or git_utils.is_working_tree_clean(repo, path):
                print(f"{path} is already committed. Revert that commit yourself (git revert <commit>), then run this again.")
                return 1
        try:
            if not retry:
                snapshots.restore(log.state_dir, args.change_id, path)
            results = _deliverer(session).rollback_targets(
                session.ingest.ingest(path), list(DeliveryTarget), version=applied["version_after"]
            )
            failed = [f"{r.target.value}: {r.message}" for r in results
                      if r.status.value not in ("rolled_back", "delivered", "rollback_unsupported")]
            if failed:
                raise OSError("the file was restored, but " + "; ".join(failed))
        except Exception as exc:  # noqa: BLE001 — a half-done rollback must be logged
            journal.event(skill, ChangeState.ROLLBACK_FAILED.value, change_id=args.change_id, detail=str(exc))
            print(f"rollback_failed: {exc}")
            return 1
        journal.event(skill, ChangeState.ROLLED_BACK.value, change_id=args.change_id, detail="requested by a person")
        shape = next((e["hunk_shape"] for e in entries if "hunk_shape" in e), None)
        if shape:
            cli._build_memory(session.config, session.root).retract_approval(skill.skill_id, shape)
        cli._build_changelog(session.config, session.root).write(log.read_all())
    print(f"{args.change_id}: rolled back")
    return 0


def register(subparsers) -> None:
    add_command(subparsers, "status", "installed versions, waiting approvals and unconfirmed applies", _run_status)
    deliver = add_command(subparsers, "deliver", "deliver a skill to its targets", _run_deliver)
    deliver.add_argument("skill", help="skill name or path")
    deliver.add_argument("--target", action="append", choices=[t.value for t in DeliveryTarget])
    rollback = add_command(subparsers, "rollback", "undo an applied change", _run_rollback)
    rollback.add_argument("change_id")
