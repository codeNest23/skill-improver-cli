"""Release-watch trigger (R2.9, plan.md §12 P6): `triggers.watch_releases_for`
fires an out-of-band Audit **only on a genuinely new release** of a named
dependency — never on every scheduled tick regardless of whether anything
actually changed. Independent of `triggers.schedule`'s main cron cadence
and of `triggers.security_watch`'s own fast track (§7) — three separate
trigger mechanisms, not one.

Not part of plan.md §11's literal file list (new, same precedent as
`git_utils.py`/`signing.py`/`budget.py`/`pull_request.py`).

**Security-advisory fast track (§7's H4), explicitly not built here:**
plan.md §12's roadmap table never assigns `triggers.security_watch` to
any phase — P6's own row names only "release-watch trigger (R2.9)."
Flagged as a real gap in the roadmap rather than silently also built
(scope creep) or silently ignored without comment.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from pathlib import Path


class ReleaseChecker(ABC):
    """Dependency inversion — checking "is there a new release" needs a
    real network call to wherever a given dependency is actually
    published, which tests substitute with a scripted fake instead of
    hitting a live registry."""

    @abstractmethod
    def latest_release(self, dependency_name: str) -> str | None:
        """Returns the latest known released version string, or None if
        it could not be determined (never raises for "not found" —
        callers treat None as "no new information," not as an error)."""


class PyPiReleaseChecker(ReleaseChecker):
    """Real implementation: queries `https://pypi.org/pypi/<name>/json`
    for `info.version`. **Cannot be exercised live in this
    environment** (no network access in the test suite, same
    constraint as every other live-network/live-API integration in
    this project — `adapters/github.py`'s remote clone,
    `ClaudeApiDeliveryAdapter`'s live calls, `GhPullRequestGateway`).
    Assumes the watched name is a PyPI package — plan.md's own
    `watch_releases_for` example (`pdfplumber`) is one; a dependency
    published elsewhere (npm, a GitHub release-only project) would need
    a different `ReleaseChecker` implementation, not assumed to exist
    here."""

    def __init__(self, timeout_seconds: float = 10.0):
        self._timeout_seconds = timeout_seconds

    def latest_release(self, dependency_name: str) -> str | None:
        url = f"https://pypi.org/pypi/{dependency_name}/json"
        try:
            with urllib.request.urlopen(url, timeout=self._timeout_seconds) as response:  # noqa: S310 — a fixed, hardcoded PyPI host, not a user-controlled URL
                data = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, json.JSONDecodeError, TimeoutError):
            return None
        return data.get("info", {}).get("version")


class ReleaseWatermarkStore:
    """`.skillimprover/release_watermarks.json`: the last release
    version seen per watched dependency, so "fires only on a NEW
    release" has something to compare against across separate CLI
    invocations (the same stateless-CLI, persisted-record pattern
    plan.md §6 already establishes for the audit log)."""

    def __init__(self, path: Path):
        self._path = path

    def get(self, dependency_name: str) -> str | None:
        return self._read().get(dependency_name)

    def set(self, dependency_name: str, version: str) -> None:
        data = self._read()
        data[dependency_name] = version
        self._write(data)

    def _read(self) -> dict:
        if not self._path.is_file():
            return {}
        try:
            return json.loads(self._path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}

    def _write(self, data: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self._path.with_name(f".{self._path.name}.tmp-{os.getpid()}")
        temp_path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(temp_path, self._path)


class ReleaseWatchStage:
    """Checks each watched dependency once; returns only the ones whose
    latest release is genuinely new since the last check (the
    watermark store is updated for *every* checked name regardless, so
    an unchanged version never re-fires on a later run, and a
    checker that couldn't determine a version doesn't silently freeze
    the watermark at a stale guess)."""

    def __init__(self, checker: ReleaseChecker, watermarks: ReleaseWatermarkStore):
        self._checker = checker
        self._watermarks = watermarks

    def check(self, watched: list[str], *, defer: bool = False) -> list[str]:
        """With `defer`, nothing is remembered until `commit()`."""
        self._seen: dict[str, str] = {}
        newly_released = []
        for dependency_name in watched:
            latest = self._checker.latest_release(dependency_name)
            if latest is None:
                continue  # couldn't determine — not a reason to fire, and not a reason to overwrite a known-good watermark
            previous = self._watermarks.get(dependency_name)
            if previous != latest:
                newly_released.append(dependency_name)
            self._seen[dependency_name] = latest
        if not defer:
            self.commit()
        return newly_released

    def commit(self) -> None:
        for dependency_name, version in self._seen.items():
            self._watermarks.set(dependency_name, version)
