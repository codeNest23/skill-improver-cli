"""`skillimp memory` and `skillimp knowledge` (plan.md §5 Memory detail, §7,
§13). Separate from cli.py, which is already past the file-length guideline."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone

from skillimprover import cli
from skillimprover.cli_common import Session, add_command
from skillimprover.git_utils import current_user_identity
from skillimprover.pipeline.journal import decisions
from skillimprover.pipeline.monitor import MonitorStore, Trigger, TriggerKind
from skillimprover.redaction import redact
from skillimprover.terminal import printable


def _run_rebuild(args: argparse.Namespace) -> int:
    session = Session(args)
    log = cli._build_audit_log(session.config, session.root)
    verification = log.verify()
    if not verification.ok:
        print(f"not rebuilding: the log is untrusted at entry {verification.broken_at}: {verification.reason}")
        return 1
    if not verification.entry_count:
        print("the log is empty; leaving the memory index as it is")
        return 0
    replayed = list(decisions(log.read_all()))
    cli._build_memory(session.config, session.root).rebuild(replayed)
    print(f"memory index rebuilt from {len(replayed)} logged decision(s)")
    return 0


def _run_note(args: argparse.Namespace) -> int:
    session = Session(args)
    skill = session.skill_named(args.skill)
    memory = cli._build_memory(session.config, session.root)
    now = datetime.now(timezone.utc).isoformat()
    typed = args.note
    if session.config.get("feedback", "redact_before_log"):
        args.note = redact(args.note)  # removing a note matches the same way
    cli._build_audit_log(session.config, session.root).append({
        "state": "user_note_removed" if args.remove else "user_note", "skill": skill.name, "skill_id": skill.skill_id,
        "note": args.note, "ts": now, "actor": {"type": "human", "id": current_user_identity()},
    })
    if args.remove:
        memory.remove_note(skill.skill_id, args.note)
        memory.remove_note(skill.skill_id, typed)  # one stored before redaction existed
    else:
        memory.record_note(skill.skill_id, args.note, now)
    print("note removed" if args.remove else "noted; audit and propose will treat it as a standing constraint")
    print(printable(f"stored as: {args.note}"))
    return 0


def _run_memory_audit(args: argparse.Namespace) -> int:
    session = Session(args)
    names = {s.skill_id: s.name for s in session.skills()}
    active = cli._build_memory(session.config, session.root).suppressions()
    for skill_id, shape, reason, at in active:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(at)).days
        print(f"{names.get(skill_id, skill_id[:12])} {shape} — {reason} ({age}d old)")
    print(f"{len(active)} active suppression(s)")
    return 0


def _run_retract(args: argparse.Namespace) -> int:
    """A cached fact turned out wrong: drop it and re-check every skill that used it."""
    session = Session(args)
    repository = cli._build_knowledge_repository(session.config, session.root)
    entry = repository.lookup(args.subject_key)
    if entry is None:
        print(f"no entry for {args.subject_key}")
        return 1
    repository.delete(args.subject_key)
    cli._build_audit_log(session.config, session.root).append({
        "state": "knowledge_retracted", "subject_key": args.subject_key, "ts": datetime.now(timezone.utc).isoformat(),
        "actor": {"type": "human", "id": current_user_identity()},
    })
    store = MonitorStore(cli._memory_db_path(session.root))
    queued = 0
    for skill in session.skills():
        if skill.name in entry.verified_by_skills:
            trigger = Trigger(
                f"revalidate:{args.subject_key}:{skill.skill_id}", TriggerKind.REVALIDATE, skill.skill_id,
                skill.source.file, {"subject_key": args.subject_key, "claim": entry.claim},
            )
            queued += store.enqueue(trigger, datetime.now(timezone.utc))
    print(f"retracted; {queued} skill(s) queued for re-checking — run `skillimp monitor run`")
    return 0


def register(subparsers) -> None:
    memory = subparsers.add_parser("memory", help="per-skill memory index operations")
    commands = memory.add_subparsers(dest="memory_command", required=True)
    add_command(commands, "rebuild", "replace the index with what the log says", _run_rebuild)
    add_command(commands, "audit", "list active suppressions and their age", _run_memory_audit)
    note = add_command(commands, "note", "add or remove a standing note on a skill", _run_note)
    note.add_argument("skill", help="skill name or path")
    note.add_argument("note")
    note.add_argument("--remove", action="store_true")

    knowledge = subparsers.add_parser("knowledge", help="shared knowledge repository")
    commands = knowledge.add_subparsers(dest="knowledge_command", required=True)
    retract = add_command(commands, "retract", "remove a wrong entry and re-check its users", _run_retract)
    retract.add_argument("subject_key", help='e.g. "lib:pdfplumber"')
