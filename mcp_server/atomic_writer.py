"""One shared locked, pinned, optimistic file-write transaction."""
from __future__ import annotations

import os

import fs_guard
from file_baseline import verify_baseline
from config import load_allowed_roots
from path_guards import is_protected_secret_file
from write_lock import workspace_write_lock


def atomic_write_bytes(cfg, target, raw_bytes, *, raw_candidate=None,
                       expected_identity=None, expected_sha256=None, reject_hardlinks=True):
    with workspace_write_lock(cfg):
        if raw_candidate is not None:
            fs_guard.validate_raw_path_syntax(str(raw_candidate))
        target = fs_guard.resolve_guarded_path(cfg, str(target))
        allowed = load_allowed_roots(cfg)
        if target in allowed.values():
            raise ValueError("Cannot overwrite an allowlisted root directory as a file.")
        if is_protected_secret_file(target):
            raise PermissionError("Access denied: protected credential or private-key file.")
        owner = fs_guard.find_owning_root(target, allowed)
        if owner is None:
            raise PermissionError("OUTSIDE_ALLOWED_ROOTS: Unauthorized write target.")
        boundary = owner[1]
        with fs_guard.pin_parent_directory(cfg, target, boundary_root=boundary, create_parents=True) as parent:
            baseline = dict(expected_identity=expected_identity, expected_sha256=expected_sha256,
                            reject_hardlinks=reject_hardlinks)
            verify_baseline(cfg, target, boundary, **baseline)
            with parent.stage(raw_bytes, ".mcp-write-") as staged:
                verify_baseline(cfg, target, boundary, **baseline)
                parent.replace(staged, target)
