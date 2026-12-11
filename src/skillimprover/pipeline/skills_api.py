"""plan.md §8's harness for SKILL.md skills: upload the package as a
throwaway skill, run the task with code execution, delete it.

This sends the skill to Anthropic (disclosed in §10), so the package is
secret-scanned first and refused on a match. The upload is logged before the
task runs and cleared after the delete; `sweep` removes anything a crash left
behind.

**Not verified against the live API** — the beta names and request shape come
from the installed SDK and plan.md F2-F4, which is why
`testing.skills_api_harness` is off by default.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone

from skillimprover.adapters.skill_md import SkillMdAdapter
from skillimprover.gateway import GatewayError
from skillimprover.models import SkillModel
from skillimprover.pipeline.deliver import ClaudeApiDeliveryAdapter
from skillimprover.pipeline.log import AuditLog

_BETAS = ["code-execution-2025-08-25", "skills-2025-10-02"]
SECRET_PATTERN = re.compile(
    rb"AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|sk-ant-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{36}"
    rb"|xox[abprs]-[A-Za-z0-9-]{10,}|(?i:(api[_-]?key|secret|password|token)\s*[:=]\s*['\"][^'\"\s]{16,}['\"])"
)
_PENDING, _CLEARED = "ephemeral_upload_pending", "ephemeral_upload_cleared"


class HarnessError(GatewayError):
    pass


def pending_uploads(entries: list[dict]) -> list[str]:
    cleared = {e.get("skill_api_id") for e in entries if e.get("state") == _CLEARED}
    return [e["skill_api_id"] for e in entries if e.get("state") == _PENDING and e["skill_api_id"] not in cleared]


class SkillsApiHarness:
    def __init__(self, client, log: AuditLog, *, model: str, budget=None):
        self._client = client
        self._log = log
        self._model = model
        self._budget = budget

    def handles(self, skill: SkillModel) -> bool:
        return skill.format == "skill_md" and skill.source.path.is_file()

    def run(self, skill: SkillModel, task: str) -> str:
        files = ClaudeApiDeliveryAdapter._build_files(skill, SkillMdAdapter())
        leaked = [name for name, content in files if SECRET_PATTERN.search(content)]
        if leaked:
            raise HarnessError(f"upload refused: a secret-like string is in {', '.join(leaked)}")
        estimate = 4096 + sum(len(content) for _name, content in files) // 4
        if self._budget:
            self._budget.ensure_available(estimate)
        try:
            created = self._client.skills.create(files=files, display_name=f"skillimprover-ephemeral-{uuid.uuid4().hex[:12]}")
        except Exception as exc:  # noqa: BLE001
            raise HarnessError(f"upload failed: {exc}") from exc
        try:
            self._record(_PENDING, created.id)
            response = self._client.beta.messages.create(
                model=self._model, max_tokens=4096, betas=_BETAS,
                container={"skills": [{"type": "custom", "skill_id": created.id, "version": "latest"}]},
                tools=[{"type": "code_execution_20250825", "name": "code_execution"}],
                messages=[{"role": "user", "content": task}],
            )
        except Exception as exc:  # noqa: BLE001
            raise HarnessError(f"test run failed: {exc}") from exc
        finally:
            self.delete(created.id)
        if self._budget:
            self._budget.charge(estimate)
        return "".join(b.text for b in response.content if getattr(b, "type", None) == "text")

    def delete(self, skill_api_id: str) -> bool:
        """Already gone counts as deleted. A failure leaves it pending."""
        try:
            try:
                for version in self._client.skills.versions.list(skill_api_id):
                    self._client.skills.versions.delete(version.version, skill_id=skill_api_id)
                self._client.skills.delete(skill_api_id)
            except Exception as exc:  # noqa: BLE001
                if getattr(exc, "status_code", None) != 404:
                    raise
        except Exception as exc:  # noqa: BLE001
            print(f"warning: could not delete ephemeral skill {skill_api_id}: {exc}")
            return False
        self._record(_CLEARED, skill_api_id)
        return True

    def sweep(self) -> list[str]:
        return [skill_id for skill_id in pending_uploads(self._log.read_all()) if self.delete(skill_id)]

    def _record(self, state: str, skill_api_id: str) -> None:
        self._log.append({"state": state, "skill_api_id": skill_api_id, "ts": datetime.now(timezone.utc).isoformat()})
