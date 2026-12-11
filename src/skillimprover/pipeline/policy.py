"""`policy` autonomy mode (plan.md §6): narrowly-scoped rules that may approve
a change without a person, only while the policy itself is approved.

The `autonomy` and `security` settings are pinned to the hash recorded by the
last `policy_change` log entry. Editing them out of band stops auto-approval
until a person runs `skillimp policy approve`.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from skillimprover.models import ApprovalDecision, Evidence, ProposedDiff, SkillModel, TestResult
from skillimprover.pipeline.approval import ApprovalStage
from skillimprover.pipeline.guards import auto_apply_blockers, tier_at_least
from skillimprover.pipeline.log import AuditLog


# Everything that decides what gets approved: loosening any of it needs a person.
PINNED = ("autonomy", "security", "quality_guards", "testing", "delivery", "research", "models", "llm")


def policy_hash(config_data: dict) -> str:
    pinned = {key: config_data.get(key) for key in PINNED}
    return hashlib.sha256(json.dumps(pinned, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def last_policy_change(log: AuditLog) -> dict | None:
    return next((e for e in reversed(log.read_all()) if e.get("state") == "policy_change"), None)


def drift(config_data: dict, log: AuditLog) -> str | None:
    """None if the pinned settings are the approved ones."""
    approved = last_policy_change(log)
    if approved is None:
        return "no policy has been approved — run `skillimp policy approve`"
    if approved.get("policy_hash") != policy_hash(config_data):
        return "policy drift: settings that control approval changed since they were approved"
    return None


class PolicyEngine:
    def __init__(self, config_data: dict, log: AuditLog, *, can_ask):
        self._data = config_data
        self._log = log
        self._can_ask = can_ask
        self.last_blockers: list[str] = []

    def can_ask(self) -> bool:
        return self._can_ask()

    def decide(
        self, skill: SkillModel, diff: ProposedDiff, result: TestResult, evidence: list[Evidence]
    ) -> ApprovalDecision | None:
        """An approval if a rule matches, else None: this engine never rejects."""
        risk = ApprovalStage.floor_risk_level(diff, result)
        evidence = [evidence[i] for i in diff.evidence_ids if 0 <= i < len(evidence)]  # only what the edit cites
        problem = drift(self._data, self._log) or (None if self._log.verify().ok else "the audit log is untrusted")
        body_lines = sum(len(s.text.splitlines()) for s in diff.apply_to(skill).body_sections)
        self.last_blockers = [problem] if problem else auto_apply_blockers(
            diff, result, evidence, risk, self._data["quality_guards"], body_lines=body_lines
        )
        if self.last_blockers:
            print("policy: needs a person — " + "; ".join(self.last_blockers))
            return None
        policy = self._data["autonomy"].get("policy") or {}
        for rule in policy.get("rules", []):
            if self._matches(rule, risk.value, diff, result, evidence):
                return ApprovalDecision(
                    approved=True, actor=f"policy:{policy.get('name', 'unnamed')}",
                    at=datetime.now(timezone.utc).isoformat(), risk_level=risk,
                )
        print("policy: no rule matches")
        return None

    @staticmethod
    def _matches(rule: dict, risk: str, diff: ProposedDiff, result: TestResult, evidence: list[Evidence]) -> bool:
        if rule.get("risk_level") != risk or len(evidence) < rule.get("min_evidence", 1):
            return False
        if rule.get("min_source_tier") and not tier_at_least(evidence, rule["min_source_tier"]):
            return False
        if rule.get("require_tests_pass", True) and not (result.new_score >= result.old_score and result.held_out_pass is True):
            return False
        return diff.change_type.value not in rule.get("exclude_change_types", [])
