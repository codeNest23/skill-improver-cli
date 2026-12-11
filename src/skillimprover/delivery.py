"""Wires stage 9 into the pipeline: which targets a given skill can go to,
retrying once, and undoing the change if delivery still fails (plan.md §9)."""

from __future__ import annotations

import dataclasses
from datetime import datetime, timezone
from pathlib import Path

from skillimprover import git_utils, snapshots
from skillimprover.adapters import FormatAdapter, is_safe_name
from skillimprover.adapters.zip import ZipAdapter
from skillimprover.models import DeliveryResult, DeliveryStatus, DeliveryTarget, InstallRecord, SkillModel
from skillimprover.pipeline.deliver import (
    ClaudeAiDeliveryAdapter,
    ClaudeApiDeliveryAdapter,
    ClaudeCodeGlobalDeliveryAdapter,
    ClaudeCodeProjectDeliveryAdapter,
    DeliverStage,
    DownloadDeliveryAdapter,
    InstallsTracker,
    file_hash,
    PlainTextDeliveryAdapter,
)
from skillimprover.state_machine import ChangeState

_LOCAL = (DeliveryTarget.CLAUDE_CODE_GLOBAL, DeliveryTarget.CLAUDE_CODE_PROJECT)
# These need a SKILL.md package; other formats only have text to hand over.
_PACKAGE_ONLY = (*_LOCAL, DeliveryTarget.CLAUDE_AI, DeliveryTarget.CLAUDE_API)


class Deliverer:
    def __init__(self, project_root: Path, journal, installs: InstallsTracker, format_adapter: FormatAdapter,
                 targets: list[str], *, api_client=None, global_skills_dir: Path | None = None,
                 state_dir: Path | None = None):
        self._root = project_root
        self._state_dir = state_dir or project_root / ".skillimprover"  # where the saved copies are
        self._journal = journal
        self._installs = installs
        self._format_adapter = format_adapter
        self._targets = [DeliveryTarget(t) for t in targets]
        self._api_client = api_client  # zero-argument callable returning an Anthropic skills resource
        self._global_dir = global_skills_dir

    def deliver(self, skill: SkillModel, targets: list[DeliveryTarget] | None = None) -> list[DeliveryResult]:
        results = []
        for target in targets or self._targets:
            refusal = self._unsuitable(skill, target)
            if refusal:
                results.append(refusal)
                continue
            try:
                stage = DeliverStage({target: self._adapter(target)}, self._installs)
                [result] = stage.deliver(skill, self._format_adapter, [target])
                if result.status is DeliveryStatus.DELIVERY_FAILED:
                    [result] = stage.deliver(skill, self._format_adapter, [target])
            except Exception as exc:  # noqa: BLE001 — reported per target; one bad target never blocks another
                result = DeliveryResult(target, DeliveryStatus.DELIVERY_FAILED, message=str(exc))
            results.append(result)
        return results

    def after_apply(self, change_id: str, skill: SkillModel, previous: SkillModel) -> tuple[str, str]:
        """(final state, what to tell the user)."""
        results = self.deliver(skill)
        detail = "; ".join(f"{r.target.value}: {r.status.value}" + (f" ({r.message})" if r.message else "") for r in results)
        failed = [r for r in results if r.status is DeliveryStatus.DELIVERY_FAILED]
        delivered = [r.target.value for r in results if r.status is DeliveryStatus.DELIVERED]
        if not failed:
            self._journal.event(skill, "delivered", change_id=change_id, targets=delivered)
            return ChangeState.DELIVERED.value, detail

        self._journal.event(skill, "delivery_failed", change_id=change_id, detail=detail)
        try:
            snapshots.restore(self._state_dir, change_id, skill.source.file)
            self.rollback_targets(previous, [DeliveryTarget(t) for t in delivered])
        except (git_utils.GitError, OSError) as exc:
            self._journal.event(skill, "rollback_failed", change_id=change_id, detail=str(exc))
            return ChangeState.ROLLBACK_FAILED.value, f"{detail}; the revert failed too: {exc}"
        self._journal.event(skill, "rolled_back", change_id=change_id, detail="delivery failed")
        return ChangeState.ROLLED_BACK.value, detail

    def rollback_targets(
        self, skill: SkillModel, targets: list[DeliveryTarget], *, version: str | None = None
    ) -> list[DeliveryResult]:
        """`skill` is the restored version. A local copy is re-written with it:
        git cannot restore one that was never committed, and nothing is deleted."""
        results = []
        for target in targets:
            installed: InstallRecord | None = self._installs.get(skill.name, target)
            if installed is None or (version is not None and installed.version != version):
                continue  # something else is there now; leave it
            if target in _LOCAL:
                results.extend(self.deliver(skill, [target]))
                continue
            result = self._adapter(target).rollback(skill, installed)
            if result.status is DeliveryStatus.ROLLED_BACK:
                if installed.skill_api_id and installed.skill_version_id:  # only that version went
                    self._installs.record(skill.name, dataclasses.replace(
                        installed, version=skill.content_hash, skill_version_id=None,
                        delivered_at=datetime.now(timezone.utc).isoformat(),
                    ))
                else:
                    self._installs.clear(skill.name, target)
            results.append(result)
        return results

    def target_dir(self, skill: SkillModel, target: DeliveryTarget) -> Path:
        base = self._global_dir or Path.home() / ".claude" / "skills"
        if target is DeliveryTarget.CLAUDE_CODE_PROJECT:
            base = self._root / ".claude" / "skills"
        return base / skill.name

    def _unsuitable(self, skill: SkillModel, target: DeliveryTarget) -> DeliveryResult | None:
        def say(status: DeliveryStatus, message: str) -> DeliveryResult:
            return DeliveryResult(target, status, message=message)

        if not is_safe_name(skill.name):
            return say(DeliveryStatus.MANUAL_ACTION_REQUIRED, f"unsafe skill name {skill.name!r}")
        if target in _PACKAGE_ONLY and skill.format != "skill_md":
            return say(DeliveryStatus.MANUAL_ACTION_REQUIRED, f"{skill.format} skills cannot be installed as a package")
        installed = self._installs.get(skill.name, target)
        other = installed and installed.source
        # A source that no longer exists was moved or renamed, not replaced by a namesake.
        if other and other != str(skill.source.file.resolve()) and Path(other).exists():
            return say(DeliveryStatus.MANUAL_ACTION_REQUIRED, f"another skill called {skill.name!r} was installed there")
        if target not in _LOCAL:
            return None
        if skill.source.kind == "git_repo":
            return say(DeliveryStatus.MANUAL_ACTION_REQUIRED, "the change is on a branch of the source repository")
        directory = self.target_dir(skill, target)
        if directory.resolve() == skill.source.path.parent.resolve():
            return say(DeliveryStatus.DELIVERED, "already in place")
        base = directory.parent
        leaves_project = target is DeliveryTarget.CLAUDE_CODE_PROJECT and self._root.resolve() not in base.resolve().parents
        if leaves_project or directory.is_symlink() or any(p.is_symlink() for p in directory.rglob("*")):
            return say(DeliveryStatus.MANUAL_ACTION_REQUIRED, f"{directory} goes through a link; not writing through it")
        if (directory / "SKILL.md").exists() and self._installs.get(skill.name, target) is None:
            # Something this tool did not put there: overwriting it could lose work.
            return say(DeliveryStatus.MANUAL_ACTION_REQUIRED, f"{directory} already holds a skill skillimp did not install")
        if installed and installed.file_hash and file_hash(str(directory)) not in (None, installed.file_hash):
            return say(DeliveryStatus.MANUAL_ACTION_REQUIRED, f"{directory} was edited by hand since it was installed")
        return None

    def _adapter(self, target: DeliveryTarget):
        downloads = self._root / ".skillimprover" / "downloads"
        packer = ZipAdapter(scratch_dir=self._root / ".skillimprover" / "scratch" / "zip")  # not relative to the cwd
        if target is DeliveryTarget.DOWNLOAD:
            return DownloadDeliveryAdapter(downloads, packer)
        if target is DeliveryTarget.CLAUDE_AI:
            return ClaudeAiDeliveryAdapter(downloads, packer)
        if target is DeliveryTarget.PLAIN_TEXT:
            return PlainTextDeliveryAdapter(downloads)
        if target is DeliveryTarget.CLAUDE_CODE_PROJECT:
            return ClaudeCodeProjectDeliveryAdapter(self._root)
        if target is DeliveryTarget.CLAUDE_CODE_GLOBAL:
            return ClaudeCodeGlobalDeliveryAdapter(self._global_dir or Path.home() / ".claude" / "skills")
        if self._api_client is None:
            raise ValueError("the claude_api target needs an API key")
        return ClaudeApiDeliveryAdapter(self._api_client())
