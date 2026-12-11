"""Advisory lock files (plan.md §6): `.skillimprover/locks/<skill_id>.lock`,
held with `flock`, so two triggers for the same skill never run the pipeline
concurrently. Also guards appends to the audit log.

The operating system drops the lock when its process ends, however it ends, so
a file left behind by a killed run blocks nothing.
"""

from __future__ import annotations

import errno
import fcntl
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


class LockWaitTimeout(Exception):
    pass


class FileLock:
    """Release removes the lock file and any directory this acquire had to
    create, so report-only commands still leave no trace on disk."""

    def __init__(self, path: Path, *, timeout_seconds: float, poll_seconds: float = 0.1):
        self._path = Path(path)
        self._timeout_seconds = timeout_seconds
        self._poll_seconds = poll_seconds
        self._created_dirs: list[Path] = []
        self._descriptor: int | None = None

    def acquire(self) -> None:
        deadline = time.monotonic() + self._timeout_seconds
        while True:
            try:
                self._create_parents()
                descriptor = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
            except OSError as exc:
                # Another holder removed the directory between these calls: try again.
                if exc.errno not in (errno.ENOENT, errno.EEXIST, errno.EINVAL) or time.monotonic() >= deadline:
                    raise
                time.sleep(self._poll_seconds)
                continue
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(descriptor)
                if time.monotonic() >= deadline:
                    raise LockWaitTimeout(
                        f"lock_wait_timeout: {self._path} is still held (pid {self._holder()}) after "
                        f"{self._timeout_seconds:g}s"
                    ) from None
                time.sleep(self._poll_seconds)
                continue
            # The previous holder may have removed the file while we were opening it.
            try:
                current = os.stat(self._path).st_ino == os.fstat(descriptor).st_ino
            except FileNotFoundError:
                current = False
            if not current:
                os.close(descriptor)
                continue
            os.ftruncate(descriptor, 0)
            os.write(descriptor, str(os.getpid()).encode("ascii"))
            self._descriptor = descriptor
            return

    def release(self) -> None:
        self._path.unlink(missing_ok=True)  # while still locked, so nobody locks a doomed file
        if self._descriptor is not None:
            os.close(self._descriptor)
            self._descriptor = None
        for directory in self._created_dirs:  # deepest first
            try:
                directory.rmdir()
            except OSError:
                break  # something else lives there now
        self._created_dirs = []

    def __enter__(self) -> "FileLock":
        self.acquire()
        return self

    def __exit__(self, *_exc) -> None:
        self.release()

    def _create_parents(self) -> None:
        missing = []
        directory = self._path.parent
        while not directory.exists():
            missing.append(directory)
            directory = directory.parent
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._created_dirs = missing or self._created_dirs

    def _holder(self) -> str:
        try:
            return self._path.read_text(encoding="utf-8").strip() or "unknown"
        except OSError:
            return "unknown"


class SkillLockManager:
    """Per-`skill_id` locks, re-entrant within one manager instance: Apply
    holds the lock across Audit through Approval/Apply, and the inner
    audit runner asks for the same one."""

    def __init__(self, locks_dir: Path, *, timeout_seconds: float):
        self._locks_dir = locks_dir
        self._timeout_seconds = timeout_seconds
        self._held: set[str] = set()

    @contextmanager
    def hold(self, key: str) -> Iterator[None]:
        if key in self._held:
            yield
            return
        with FileLock(self._locks_dir / f"{key}.lock", timeout_seconds=self._timeout_seconds):
            self._held.add(key)
            try:
                yield
            finally:
                self._held.discard(key)
