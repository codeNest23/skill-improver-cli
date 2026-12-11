"""Stage 9: Deliver — dispatches to the delivery adapters (Download, Claude
Code global/project, claude.ai, Claude API, plain text). plan.md §5 stage
9, §9.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path

from skillimprover import git_utils
from skillimprover.adapters import FormatAdapter
from skillimprover.adapters.zip import ZipAdapter
from skillimprover.git_utils import GitError
from skillimprover.models import DeliveryResult, DeliveryStatus, DeliveryTarget, InstallRecord, SkillModel
from skillimprover.pipeline.log import AuditLog


def file_hash(directory: str | None) -> str | None:
    """Of every file installed in `directory`; None for a target that is not a skill folder."""
    root = Path(directory or "")
    if not directory or not (root / "SKILL.md").is_file():
        return None
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


class InstallsTracker:
    """Reads/writes `.skillimprover/installs.json`; every write is
    itself a logged stage-10 event (plan.md §9) — never hand-edited,
    and never trusted as its own source of truth by anything that could
    instead replay the log."""

    def __init__(self, installs_path: Path, log: AuditLog):
        self._installs_path = installs_path
        self._log = log

    def get(self, skill_name: str, target: DeliveryTarget) -> InstallRecord | None:
        raw = self._read().get(skill_name, {}).get(target.value)
        if raw is None:
            return None
        return InstallRecord(
            target=target,
            version=raw["version"],
            delivered_at=raw["delivered_at"],
            skill_api_id=raw.get("skill_api_id"),
            skill_version_id=raw.get("skill_version_id"),
            source=raw.get("source"),
            file_hash=raw.get("file_hash"),
        )

    def record(self, skill_name: str, record: InstallRecord) -> None:
        data = self._read()
        entry = {"version": record.version, "delivered_at": record.delivered_at}
        if record.skill_api_id:
            entry["skill_api_id"] = record.skill_api_id
        for name in ("skill_version_id", "source", "file_hash"):
            if getattr(record, name):
                entry[name] = getattr(record, name)
        data.setdefault(skill_name, {})[record.target.value] = entry
        self._write(data)
        self._log_change(skill_name, record.target, entry)

    def clear(self, skill_name: str, target: DeliveryTarget) -> None:
        data = self._read()
        data.get(skill_name, {}).pop(target.value, None)
        self._write(data)
        self._log_change(skill_name, target, None)

    def _log_change(self, skill_name: str, target: DeliveryTarget, entry: dict | None) -> None:
        self._log.append(
            {
                "state": "installs_updated",
                "skill": skill_name,
                "target": target.value,
                "ts": datetime.now(timezone.utc).isoformat(),
                "entry": entry,
            }
        )

    def _read(self) -> dict:
        if not self._installs_path.is_file():
            return {}
        try:
            return json.loads(self._installs_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}

    def _write(self, data: dict) -> None:
        self._installs_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self._installs_path.with_name(f".{self._installs_path.name}.tmp-{os.getpid()}")
        temp_path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(temp_path, self._installs_path)


class DeliveryAdapter(ABC):
    """One per plan.md §9 row. `deliver`/`rollback` both take the prior
    `InstallRecord` for this target (None if never delivered here
    before) — exactly what each needs differs by target, but passing it
    uniformly means `DeliverStage` doesn't need to know which adapter
    needs it."""

    target: DeliveryTarget

    @abstractmethod
    def deliver(self, skill: SkillModel, format_adapter: FormatAdapter, prior: InstallRecord | None) -> DeliveryResult: ...

    @abstractmethod
    def rollback(self, skill: SkillModel, installed: InstallRecord) -> DeliveryResult: ...


def _changelog_entry_text(skill: SkillModel, changelog_dir: Path | None = None) -> str:
    history = changelog_dir / f"{skill.name}.md" if changelog_dir else None
    if history and history.is_file():
        return history.read_text(encoding="utf-8")
    return (
        f"# {skill.name} — delivered {datetime.now(timezone.utc).isoformat()}\n\n"
        f"content_hash: {skill.content_hash}\n"
    )


class DownloadDeliveryAdapter(DeliveryAdapter):
    """plan.md §9: "Zip the skill folder... with the changelog entry
    included inside the zip." Automatable, pure local filesystem."""

    target = DeliveryTarget.DOWNLOAD

    def __init__(self, downloads_dir: Path, zip_adapter: ZipAdapter | None = None):
        self._downloads_dir = downloads_dir
        self._zip_adapter = zip_adapter or ZipAdapter()

    def deliver(self, skill: SkillModel, format_adapter: FormatAdapter, prior: InstallRecord | None) -> DeliveryResult:
        zip_path = self._downloads_dir / f"{skill.name}-{skill.content_hash[:8]}.zip"
        try:
            self._zip_adapter.write_full(skill, zip_path, extra_files={
                "CHANGELOG_ENTRY.md": _changelog_entry_text(skill, self._downloads_dir.parent / "changelog")
            })
        except OSError as exc:
            return DeliveryResult(target=self.target, status=DeliveryStatus.DELIVERY_FAILED, message=str(exc))
        return DeliveryResult(target=self.target, status=DeliveryStatus.DELIVERED, installed_path_or_url=str(zip_path))

    def rollback(self, skill: SkillModel, installed: InstallRecord) -> DeliveryResult:
        """plan.md §9: "trivial, it's just files; re-download the prior
        changelog'd version" — there is no *live* state a download zip
        overwrites, so rollback has nothing to undo beyond the file
        existing, which is already true."""
        return DeliveryResult(target=self.target, status=DeliveryStatus.ROLLED_BACK, message="a download has no live state to undo")


class _GitBackedLocalDeliveryAdapter(DeliveryAdapter):
    """Shared rollback logic for the two "write through the same
    adapter that produced the model" targets (plan.md §9) — Claude Code
    global/project differ only in *which* directory they write to."""

    def _target_dir(self, skill: SkillModel) -> Path:
        raise NotImplementedError

    def deliver(self, skill: SkillModel, format_adapter: FormatAdapter, prior: InstallRecord | None) -> DeliveryResult:
        target_dir = self._target_dir(skill)
        try:
            format_adapter.write_full(skill, target_dir)
        except OSError as exc:
            return DeliveryResult(target=self.target, status=DeliveryStatus.DELIVERY_FAILED, message=str(exc))
        return DeliveryResult(target=self.target, status=DeliveryStatus.DELIVERED, installed_path_or_url=str(target_dir))

    def rollback(self, skill: SkillModel, installed: InstallRecord) -> DeliveryResult:
        target_dir = self._target_dir(skill)
        repo_root = git_utils.find_repo_root(target_dir)
        if repo_root is None:
            return DeliveryResult(
                target=self.target,
                status=DeliveryStatus.ROLLBACK_UNSUPPORTED,
                message=f"{target_dir} is not inside a git repo — nothing to restore from",
            )
        try:
            git_utils.checkout_head(repo_root, target_dir / "SKILL.md")
        except GitError as exc:
            return DeliveryResult(target=self.target, status=DeliveryStatus.DELIVERY_FAILED, message=str(exc))
        return DeliveryResult(target=self.target, status=DeliveryStatus.ROLLED_BACK)


class ClaudeCodeGlobalDeliveryAdapter(_GitBackedLocalDeliveryAdapter):
    target = DeliveryTarget.CLAUDE_CODE_GLOBAL

    def __init__(self, claude_home_skills_dir: Path):
        self._claude_home_skills_dir = claude_home_skills_dir  # normally ~/.claude/skills — injectable so tests never touch the real one

    def _target_dir(self, skill: SkillModel) -> Path:
        return self._claude_home_skills_dir / skill.name


class ClaudeCodeProjectDeliveryAdapter(_GitBackedLocalDeliveryAdapter):
    """Adds the optional branch+commit+best-effort-PR step plan.md §9
    describes for `review`/`policy` modes (never `pull_request` mode,
    where Approval itself already did this — see §6's stage-mapping
    note, P4)."""

    target = DeliveryTarget.CLAUDE_CODE_PROJECT

    def __init__(self, project_root: Path, open_pr: bool = False):
        self._project_root = project_root
        self._open_pr = open_pr

    def _target_dir(self, skill: SkillModel) -> Path:
        return self._project_root / ".claude" / "skills" / skill.name

    def deliver(self, skill: SkillModel, format_adapter: FormatAdapter, prior: InstallRecord | None) -> DeliveryResult:
        result = super().deliver(skill, format_adapter, prior)
        if result.status is not DeliveryStatus.DELIVERED or not self._open_pr:
            return result

        repo_root = git_utils.find_repo_root(self._project_root)
        if repo_root is None:
            return DeliveryResult(target=self.target, status=result.status, installed_path_or_url=result.installed_path_or_url, message="not in a git repo — commit/PR skipped")

        branch_name = f"skillimp/deliver-{git_utils.branch_slug(skill.name)}-{uuid.uuid4().hex[:8]}"
        try:
            git_utils.create_branch(repo_root, branch_name)
            git_utils.commit_paths(repo_root, [self._target_dir(skill)], f"skillimp: deliver {skill.name}")
        except GitError as exc:
            return DeliveryResult(target=self.target, status=result.status, installed_path_or_url=result.installed_path_or_url, message=f"branch/commit failed: {exc}")

        if not git_utils.push_branch_best_effort(repo_root, branch_name):
            return DeliveryResult(
                target=self.target,
                status=result.status,
                installed_path_or_url=result.installed_path_or_url,
                message=f"committed on branch {branch_name}, but push failed (no remote/auth) — push and open a PR manually",
            )
        pr_message = self._open_pr_best_effort(repo_root, branch_name)
        return DeliveryResult(target=self.target, status=result.status, installed_path_or_url=result.installed_path_or_url, message=pr_message)

    @staticmethod
    def _open_pr_best_effort(repo_root: Path, branch_name: str) -> str:
        """Uses the user's own already-authenticated `gh` — never a
        hard failure if `gh` is missing or unauthenticated (plan.md §9:
        "the tool never stores or requests git credentials itself")."""
        try:
            result = subprocess.run(
                ["gh", "pr", "create", "--fill", "--head", branch_name], cwd=repo_root, capture_output=True, text=True, timeout=30
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            return f"pushed branch {branch_name}; could not run `gh pr create` ({exc}) — open the PR manually"
        if result.returncode == 0:
            return result.stdout.strip()
        return f"pushed branch {branch_name}; `gh pr create` failed ({result.stderr.strip()}) — open the PR manually"


class ClaudeAiDeliveryAdapter(DeliveryAdapter):
    """plan.md §9: not automatable (F7) — "say this plainly rather than
    reaching for browser automation." Builds the upload-ready zip and
    nothing more."""

    target = DeliveryTarget.CLAUDE_AI

    def __init__(self, downloads_dir: Path, zip_adapter: ZipAdapter | None = None):
        self._downloads_dir = downloads_dir
        self._zip_adapter = zip_adapter or ZipAdapter()

    def deliver(self, skill: SkillModel, format_adapter: FormatAdapter, prior: InstallRecord | None) -> DeliveryResult:
        zip_path = self._downloads_dir / f"{skill.name}-claude-ai.zip"
        try:
            self._zip_adapter.write_full(skill, zip_path)
        except OSError as exc:
            return DeliveryResult(target=self.target, status=DeliveryStatus.DELIVERY_FAILED, message=str(exc))
        instructions = (
            f"No upload API exists for claude.ai's own skill library (plan.md F7) — upload {zip_path} "
            "by hand: claude.ai -> Settings -> Capabilities -> Skills -> Upload skill."
        )
        return DeliveryResult(target=self.target, status=DeliveryStatus.MANUAL_ACTION_REQUIRED, installed_path_or_url=str(zip_path), message=instructions)

    def rollback(self, skill: SkillModel, installed: InstallRecord) -> DeliveryResult:
        return DeliveryResult(
            target=self.target, status=DeliveryStatus.ROLLBACK_UNSUPPORTED, message="claude.ai delivery is manual-only — remove/replace the skill by hand in claude.ai's own UI"
        )


class ClaudeApiDeliveryAdapter(DeliveryAdapter):
    """plan.md §9, F13: first delivery via `skills.create`, redelivery
    via `skills.versions.create` against the recorded `skill_api_id` —
    an update, not a new skill object. `skills_client` is injected
    (dependency inversion): the real `anthropic.Anthropic(...).skills`
    resource, or a fake with the same shape for tests — this cannot be
    live-verified without a real API key (same constraint as every
    other `ModelGateway`-adjacent piece in this project)."""

    target = DeliveryTarget.CLAUDE_API

    def __init__(self, skills_client, zip_adapter: ZipAdapter | None = None):
        self._skills_client = skills_client
        self._zip_adapter = zip_adapter or ZipAdapter()

    def deliver(self, skill: SkillModel, format_adapter: FormatAdapter, prior: InstallRecord | None) -> DeliveryResult:
        files = self._build_files(skill, format_adapter)
        try:
            if prior and prior.skill_api_id:
                version = self._skills_client.versions.create(skill_id=prior.skill_api_id, files=files)
                version_id = getattr(version, "version", str(version))
                return DeliveryResult(
                    target=self.target, status=DeliveryStatus.DELIVERED, installed_path_or_url=prior.skill_api_id,
                    skill_api_id=prior.skill_api_id, skill_version_id=version_id, message=f"updated as version {version_id}",
                )
            created = self._skills_client.create(files=files, display_name=skill.name)
            return DeliveryResult(target=self.target, status=DeliveryStatus.DELIVERED, installed_path_or_url=created.id, skill_api_id=created.id)
        except Exception as exc:  # noqa: BLE001 — a delivery failure, not a retried gateway call; reported, never raised past here
            return DeliveryResult(target=self.target, status=DeliveryStatus.DELIVERY_FAILED, message=str(exc))

    def rollback(self, skill: SkillModel, installed: InstallRecord) -> DeliveryResult:
        if installed.skill_api_id is None:
            return DeliveryResult(target=self.target, status=DeliveryStatus.ROLLBACK_UNSUPPORTED, message="no prior delivery recorded — nothing to roll back")
        try:
            if installed.skill_version_id:
                # this delivery was an *update* — remove just that version, the skill and its earlier version survive
                self._skills_client.versions.delete(installed.skill_version_id, skill_id=installed.skill_api_id)
            else:
                # this was the *first* delivery — nothing earlier to preserve, remove the whole skill object
                self._skills_client.delete(installed.skill_api_id)
        except Exception as exc:  # noqa: BLE001
            return DeliveryResult(target=self.target, status=DeliveryStatus.DELIVERY_FAILED, message=str(exc))
        return DeliveryResult(target=self.target, status=DeliveryStatus.ROLLED_BACK)

    @staticmethod
    def _build_files(skill: SkillModel, format_adapter: FormatAdapter) -> list[tuple[str, bytes]]:
        """F2: "all files must be in the same top-level directory and
        must include a SKILL.md file at the root of that directory" —
        built as individual (path, bytes) entries rather than a zip
        blob, preserving that structure through the filename strings
        themselves."""
        import tempfile

        with tempfile.TemporaryDirectory() as staging:
            skill_dir = Path(staging) / skill.name
            format_adapter.write_full(skill, skill_dir)
            files = []
            for file_path in sorted(skill_dir.rglob("*")):
                if file_path.is_file():
                    arcname = f"{skill.name}/{file_path.relative_to(skill_dir)}"
                    files.append((arcname, file_path.read_bytes()))
            return files


class PlainTextDeliveryAdapter(DeliveryAdapter):
    """plan.md §9: "Render the normalized body back into the adapter's
    native text shape for copy-paste." Writes a `.txt` file (so delivery
    is confirmable, matching "Automatable: Yes") and prints it."""

    target = DeliveryTarget.PLAIN_TEXT

    def __init__(self, downloads_dir: Path):
        self._downloads_dir = downloads_dir

    def deliver(self, skill: SkillModel, format_adapter: FormatAdapter, prior: InstallRecord | None) -> DeliveryResult:
        from skillimprover.adapters import render_sections

        text = render_sections(skill)
        target_path = self._downloads_dir / f"{skill.name}.txt"
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(text, encoding="utf-8")
        except OSError as exc:
            return DeliveryResult(target=self.target, status=DeliveryStatus.DELIVERY_FAILED, message=str(exc))
        print(text)
        return DeliveryResult(target=self.target, status=DeliveryStatus.DELIVERED, installed_path_or_url=str(target_path))

    def rollback(self, skill: SkillModel, installed: InstallRecord) -> DeliveryResult:
        return DeliveryResult(target=self.target, status=DeliveryStatus.ROLLED_BACK, message="plain text has no live state to undo")


class DeliverStage:
    """Dispatches to each configured target's adapter, tracking results
    through `InstallsTracker`. One bad target never blocks another —
    the same "a transient failure processing one thing is not a reason
    to abort the whole run" principle already used throughout."""

    def __init__(self, adapters: dict[DeliveryTarget, DeliveryAdapter], installs: InstallsTracker):
        self._adapters = adapters
        self._installs = installs

    def deliver(self, skill: SkillModel, format_adapter: FormatAdapter, targets: list[DeliveryTarget]) -> list[DeliveryResult]:
        results = []
        for target in targets:
            adapter = self._adapters.get(target)
            if adapter is None:
                results.append(DeliveryResult(target=target, status=DeliveryStatus.DELIVERY_FAILED, message="no adapter registered for this target"))
                continue
            prior = self._installs.get(skill.name, target)
            result = adapter.deliver(skill, format_adapter, prior)
            if result.status is DeliveryStatus.DELIVERED:
                self._installs.record(
                    skill.name,
                    InstallRecord(
                        target=target,
                        version=skill.content_hash,
                        delivered_at=datetime.now(timezone.utc).isoformat(),
                        skill_api_id=result.skill_api_id,
                        skill_version_id=result.skill_version_id,
                        source=str(skill.source.file.resolve()),
                        file_hash=file_hash(result.installed_path_or_url),
                    ),
                )
            results.append(result)
        return results
