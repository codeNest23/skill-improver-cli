"""`skillimp policy approve|audit` and `skillimp cleanup` (plan.md §6, §8)."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone

import yaml

from skillimprover import cli
from skillimprover.cli_common import Session, add_command
from skillimprover.git_utils import current_user_identity
from skillimprover.pipeline.policy import PINNED, drift, last_policy_change, policy_hash


def _show(config_data: dict) -> None:
    print(yaml.safe_dump({k: config_data.get(k) for k in PINNED}, sort_keys=False))


def _confirm_and_record(session: Session, log) -> int:
    if not sys.stdin.isatty():
        print("approving a policy needs a person at a terminal")
        return 1
    _show(session.config.raw)
    if input("Approve these settings? [y/N]: ").strip().lower() != "y":
        print("not approved")
        return 1
    # Derived here, never taken from the config file (plan.md §6).
    approved_by, approved_at = current_user_identity(), datetime.now(timezone.utc).isoformat()
    log.append({
        "state": "policy_change", "policy_hash": policy_hash(session.config.raw), "actor": approved_by,
        "approved_by": approved_by, "approved_at": approved_at, "ts": approved_at,
    })
    print(f"approved by {approved_by}")
    return 0


def _run_approve(args: argparse.Namespace) -> int:
    session = Session(args)
    return _confirm_and_record(session, cli._build_audit_log(session.config, session.root))


def _run_audit(args: argparse.Namespace) -> int:
    """Periodic re-confirmation, so a policy does not drift into approving everything."""
    session = Session(args)
    log = cli._build_audit_log(session.config, session.root)
    last = last_policy_change(log)
    if last:
        print(f"last approved by {last.get('approved_by')} at {last.get('approved_at')}")
    problem = drift(session.config.raw, log)
    print(problem or "settings match the approved policy")
    auto = [e for e in log.read_all() if e.get("state") == "approved" and str(e.get("actor", "")).startswith("policy:")]
    print(f"{len(auto)} change(s) approved by policy so far")
    return _confirm_and_record(session, log) if sys.stdin.isatty() else (1 if problem else 0)


def _run_cleanup(args: argparse.Namespace) -> int:
    session = Session(args)
    harness = cli._build_harness(session.config, cli._build_audit_log(session.config, session.root))
    if harness is None:
        print(f"{session.config.api_key_env} is not set")
        return 1
    print(f"deleted {len(harness.sweep())} leftover test upload(s)")
    return 0


def register(subparsers) -> None:
    policy = subparsers.add_parser("policy", help="approve and re-check the autonomy policy")
    commands = policy.add_subparsers(dest="policy_command", required=True)
    add_command(commands, "approve", "record approval of the current settings", _run_approve)
    add_command(commands, "audit", "check for drift and re-confirm", _run_audit)
    add_command(subparsers, "cleanup", "delete test uploads left behind by an interrupted run", _run_cleanup)
