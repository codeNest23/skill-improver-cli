"""The local HMAC signing key that authenticates audit-log entries
(plan.md §6's C1 fix). Not part of plan.md §11's literal file list —
one small, focused module for a security-sensitive concern, same
justification as `gateway.py`/`config.py` already being separate files.

The key lives at `~/.skillimprover/keys/<sha256(project_root)>.key`,
*never* inside the project tree or `.skillimprover/` — deliberately
outside the script-execution sandbox's reach (which is confined to the
project working directory) and outside what gets committed to the
project's own git history.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import tempfile
from pathlib import Path


class SigningKeyStore:
    """Generates the key on first use, loads it on every call after
    that. `base_dir` defaults to the real `~/.skillimprover/keys/`
    location; tests inject a tmp_path so they never touch the real
    user's home directory."""

    def __init__(self, base_dir: Path | None = None):
        self._base_dir = base_dir or (Path.home() / ".skillimprover" / "keys")

    def load_or_create(self, project_root: Path) -> bytes:
        key_path = self._key_path(project_root)
        if not key_path.is_file():
            key_path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temp_name = tempfile.mkstemp(dir=key_path.parent)  # mode 0600
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(secrets.token_bytes(32))
                os.link(temp_name, key_path)  # appears whole, and never replaces another run's key
            except FileExistsError:
                pass
            finally:
                os.unlink(temp_name)
        key = key_path.read_bytes()
        if len(key) != 32:  # signing with an empty key would let anyone forge entries
            raise OSError(f"{key_path} is damaged; move it away to start a new audit log")
        return key

    def anchor_path(self, project_root: Path) -> Path:
        """Where the log's last hash is remembered, outside the project tree."""
        return self._key_path(project_root).with_suffix(".tail")

    def _key_path(self, project_root: Path) -> Path:
        project_hash = hashlib.sha256(str(project_root.resolve()).encode("utf-8")).hexdigest()
        return self._base_dir / f"{project_hash}.key"


def sign(key: bytes, hash_hex: str) -> str:
    """`mac = HMAC-SHA256(local_signing_key, hash)` (plan.md §6)."""
    return hmac.new(key, hash_hex.encode("utf-8"), hashlib.sha256).hexdigest()


def verify(key: bytes, hash_hex: str, mac_hex: str) -> bool:
    return hmac.compare_digest(sign(key, hash_hex), mac_hex)
