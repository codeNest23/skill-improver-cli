"""Commands about where skills come from: `discover` (with marker
insertion), `paste`, `tests`, and cloning for `--repo` (plan.md §4)."""

from __future__ import annotations

import argparse
import difflib
import hashlib
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml

from skillimprover import cli
from skillimprover.adapters import atomic_write, slugify_heading
from skillimprover.adapters.embedded import EmbeddedAdapter
from skillimprover.adapters.pasted import PastedAdapter
from skillimprover.cli_common import Session, add_command
from skillimprover.git_utils import current_user_identity
from skillimprover.pipeline.ingest import NoAdapterError
from skillimprover.pipeline.project_ingest import ConfirmedTests, MarkerHashes
from skillimprover.terminal import printable


def _ask(question: str) -> bool:
    return input(f"{question} [y/N]: ").strip().lower() == "y"


def clone_repo(url: str, project_root: Path) -> Path:
    """Clone (or fast-forward) into the scratch area using the user's own git
    credentials; this tool never stores or asks for any."""
    target = project_root / ".skillimprover" / "scratch" / "github" / hashlib.sha256(url.encode()).hexdigest()[:16]
    if (target / ".git").is_dir():
        command = ["git", "-C", str(target), "pull", "-q", "--ff-only"]
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        command = ["git", "clone", "-q", "--", url, str(target)]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f"could not fetch {url}: {result.stderr.strip()}")
    return target


def _save_discovery(root: Path, include: list[str], exclude: list[str]) -> None:
    path = root / ".skillimprover" / "config.yaml"
    data = (yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else None) or {}
    data.setdefault("discovery", {}).update(include=include, exclude=exclude)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _run_discover(args: argparse.Namespace) -> int:
    session = Session(args)
    config, root = session.config, session.root
    service = cli.DiscoveryService(root, scan_paths=config.discovery_scan_paths, include=[], exclude=[])
    include, exclude = list(config.discovery_include), list(config.discovery_exclude)
    interactive = sys.stdin.isatty()
    changed = False
    for number, path in enumerate(service.discover(), 1):
        try:
            skill = session.ingest.ingest(path)
        except (NoAdapterError, OSError):
            continue  # excluded paths are not even named
        label = str(path.relative_to(root)) if path.is_relative_to(root) else str(path)
        print(f"{number}. {label}  [{skill.format}] {skill.name} — {skill.description[:60]}")
        if interactive and label not in include and label not in exclude:
            (include if _ask("   Track this skill?") else exclude).append(label)
            changed = True
    if changed:
        _save_discovery(root, include, exclude)
        print("selection saved to .skillimprover/config.yaml")
    _propose_markers(session, interactive)
    return 0


def _propose_markers(session: Session, interactive: bool) -> None:
    """The tool never adds markers on its own: each is an approval-gated change."""
    for name in ("CLAUDE.md", "AGENTS.md"):
        path = session.root / name
        if not path.is_file() or EmbeddedAdapter().can_handle(path):
            continue
        text = path.read_text(encoding="utf-8")
        found = EmbeddedAdapter.detect_candidate_section(text)
        if not found:
            continue
        start, end = found["line_range"]
        marker = slugify_heading(found["heading"], used=set())
        lines = text.splitlines()
        marked = [*lines[: start - 1], f"<!-- skillimp:{marker}:start -->", *lines[start - 1 : end],
                  f"<!-- skillimp:{marker}:end -->", *lines[end:]]
        new_text = "\n".join(marked) + "\n"
        print(f"\n{name}: wrap lines {start}-{end} ('{found['heading']}') as a tracked skill?")
        if not interactive:
            print("  run `skillimp discover` in a terminal to decide")
            continue
        diff = "".join(difflib.unified_diff(text.splitlines(True), new_text.splitlines(True), name, name))
        print(diff)
        approved = _ask("Add these markers?")
        log = cli._build_audit_log(session.config, session.root)
        entry = {"change_id": f"chg_{uuid.uuid4().hex[:12]}", "skill": marker, "change_type": "add_markers"}
        for state, extra in (("proposed", {"diff": diff}), ("approved" if approved else "rejected", {"actor": current_user_identity()})):
            log.append({**entry, "state": state, "ts": datetime.now(timezone.utc).isoformat(), **extra})
        if not approved:
            continue
        atomic_write(path, new_text)  # keeps CRLF line endings and permissions
        skill = session.ingest.ingest(path)
        MarkerHashes(session.root / ".skillimprover" / "markers.json").set(skill.skill_id, EmbeddedAdapter.outside_hash(path))


def _run_paste(args: argparse.Namespace) -> int:
    """Pasted text has no file: "write-back" is printing it to paste again."""
    session = Session(args)
    text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
    skill = PastedAdapter().read_text(text)
    runner = cli._build_audit_runner(session.config, cli._build_gateway(session.config), session.root)
    result = runner.run_skill(skill)
    print(cli.TextReportFormatter().format([result]))
    for outcome in filter(None, result.proposals):
        print(printable(f"\n--- revised text for: {outcome.diff.finding.detail} ---"))
        for flag in outcome.diff.risk_flags:
            print(printable(f"Warning: this edit {flag}."))
        print(printable(PastedAdapter().render(skill, outcome.diff)))
    return 0


def _run_tests(args: argparse.Namespace) -> int:
    session = Session(args)
    skill = session.skill_named(args.skill)
    if not sys.stdin.isatty():
        print("confirming tests needs a terminal")
        return 1
    store = ConfirmedTests(session.root / ".skillimprover" / "tests")
    kept = store.load(skill.skill_id)
    stage = cli._build_test_stage(session.config, cli._build_gateway(session.config))
    for test in stage.generate_tests(skill):
        if _ask(printable(f"Use this as a test (section {test.covers_section or '-'})?\n  {test.input}\n")):
            kept.append(type(test)(f"confirmed-{uuid.uuid4().hex[:8]}", test.input, test.covers_section, True))
    store.save(skill.skill_id, kept)
    print(f"{len(kept)} confirmed test(s) for {skill.name}")
    return 0


def register(subparsers) -> None:
    add_command(subparsers, "discover", "list skills, choose which to track, offer markers", _run_discover)
    paste = add_command(subparsers, "paste", "check pasted skill text and print revisions", _run_paste)
    paste.add_argument("file", nargs="?", default="-", help="file to read, or - for stdin")
    tests = add_command(subparsers, "tests", "generate tests for a skill and confirm each one", _run_tests)
    tests.add_argument("skill", help="skill name or path")
