"""Shared secret/credential file detection guards for workspace and Git tools."""

from __future__ import annotations

import fnmatch
from pathlib import Path

ALLOWED_SECRET_TEMPLATES: frozenset[str] = frozenset(
    {
        ".env.example",
        ".env.sample",
        ".env.template",
        ".env.dist",
        ".env.schema",
    }
)

PROTECTED_SECRET_EXACT_NAMES: frozenset[str] = frozenset(
    {
        ".env",
        ".npmrc",
        ".pypirc",
        ".netrc",
        "_netrc",
    }
)

PROTECTED_SECRET_SUFFIXES: frozenset[str] = frozenset(
    {
        ".pem",
        ".key",
        ".pfx",
        ".p12",
        ".kdbx",
    }
)

PROTECTED_SECRET_GLOBS: tuple[str, ...] = (
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "client_secret*.json",
)


def is_protected_secret_file(path: Path | str) -> bool:
    """Return True if *path* matches protected project credential/private-key rules.

    Defeats Win32 NTFS trailing dot/space normalization (e.g. ``.env ``) and
    NTFS Alternate Data Streams (e.g. ``.env::$DATA``, ``server.key:$DATA``).
    """
    raw_str = str(path).replace("\\", "/").rstrip("/")
    if not raw_str:
        return False
    raw_name = raw_str.rsplit("/", 1)[-1].lower()
    # Strip Windows NTFS Alternate Data Stream suffix (e.g. ".env::$data")
    base_name = raw_name.split(":", 1)[0]
    # Strip trailing dots/spaces to defeat Win32 NTFS path normalization tricks (e.g. ".env ").
    name = base_name.rstrip(" .")
    if not name:
        return False
    if raw_name in ALLOWED_SECRET_TEMPLATES or name in ALLOWED_SECRET_TEMPLATES:
        return False
    if name in PROTECTED_SECRET_EXACT_NAMES or name.startswith(".env."):
        return True
    if Path(name).suffix in PROTECTED_SECRET_SUFFIXES:
        return True
    return any(fnmatch.fnmatch(name, pattern) for pattern in PROTECTED_SECRET_GLOBS)
