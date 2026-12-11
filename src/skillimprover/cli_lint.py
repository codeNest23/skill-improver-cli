"""`skillimp lint` — free and offline."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from skillimprover import cli
from skillimprover.cli_common import add_command
from skillimprover.config import ConfigLoader
from skillimprover.lint import PROFILES, lint
from skillimprover.terminal import printable


def _run_lint(args: argparse.Namespace) -> int:
    root = Path(args.project_root).resolve()
    config = ConfigLoader().load(root)
    args.paths = [root / p for p in args.paths]
    files = []
    for path in cli._discovery_for(args, config, root).discover():
        files.append(path / "SKILL.md" if path.is_dir() else path)
    files = [f for f in files if f.name == "SKILL.md"]
    if not files:
        print("no SKILL.md found")
        return 2  # a CI step that checks nothing must not pass
    problems = [p for f in files for p in lint(f, args.profile)]
    errors = sum(p.level == "error" for p in problems)
    if args.format == "json":
        print(json.dumps([asdict(p) for p in problems], indent=2))
    else:
        for problem in problems:
            print(printable(f"{problem.path}: {problem.level} [{problem.rule}] {problem.message}"))
        print(f"{len(files)} skill(s) checked: {errors} error(s), {len(problems) - errors} warning(s)")
    return 1 if errors or (args.strict and problems) else 0


def register(subparsers) -> None:
    parser = add_command(subparsers, "lint", "check SKILL.md files against the specification (no model, no key)", _run_lint)
    parser.add_argument("paths", nargs="*", type=Path, help="skill paths (default: config's discovery.scan_paths)")
    parser.add_argument("--profile", choices=PROFILES, default="spec", help="which rules apply (default: spec)")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--strict", action="store_true", help="warnings fail too")
